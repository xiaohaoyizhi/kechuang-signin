# -*- coding: utf-8 -*-
"""科创生签到系统 - 教师端
功能：启动/停止签到服务器、管理学生、查看在线屏幕、查看签到记录与科创项目。
"""
import os
import re
import csv
import math
import time
import base64
import socket
import threading
import queue
import io
import webbrowser
import tkinter as tk
from tkinter import ttk, messagebox, filedialog
from datetime import datetime

import config
import protocol as proto
import server as server_mod
import face_engine
import face_ui
import ui_theme
import uistate
import excel_export
import applog

# 推送/通知类消息：直接更新 UI，不进入响应队列（避免与请求响应乱序）
PUSH_TYPES = {"online_update", "checkin_event", "project_event",
              "project_update", "screen_frame", "screen_offline", "data",
              "face_check_event", "kicked"}

# 屏幕墙缩略图尺寸（固定尺寸便于复用 PhotoImage）
WALL_THUMB_W = 260
WALL_THUMB_H = 160

try:
    from PIL import Image, ImageTk
except Exception:
    Image = ImageTk = None


# 屏幕查看窗口
class WatchWindow:
    def __init__(self, master, student_id, name, on_close_cb):
        self.student_id = student_id
        self.name = name
        self.on_close_cb = on_close_cb
        self.win = tk.Toplevel(master)
        self.win.title("屏幕监控 - %s（%s）" % (name, student_id))
        self.win.geometry("980x620")
        self.lbl_img = ttk.Label(self.win)
        self.lbl_img.pack(expand=True, fill="both", padx=4, pady=4)
        self.lbl_info = ttk.Label(self.win, text="等待画面…", foreground="gray")
        self.lbl_info.pack(side="bottom", pady=4)
        self._photo = None
        self.win.protocol("WM_DELETE_WINDOW", self.close)

    def update_frame(self, frame_b64):
        if Image is None:
            return
        try:
            raw = base64.b64decode(frame_b64)
            img = Image.open(io.BytesIO(raw))
            # 适配窗口
            w = self.win.winfo_width() - 20
            h = self.win.winfo_height() - 60
            if w > 100 and h > 100:
                img.thumbnail((w, h), Image.LANCZOS)
            self._photo = ImageTk.PhotoImage(img)
            self.lbl_img.config(image=self._photo)
            self.lbl_info.config(text="%s  %s  实时画面" %
                                 (self.name, time.strftime("%H:%M:%S")))
        except Exception:
            pass

    def close(self):
        try:
            self.on_close_cb(self.student_id)
        except Exception:
            pass
        self.win.destroy()


class TeacherApp:
    def __init__(self, root):
        self.root = root
        self.root.title("科创生签到系统 - 教师端 v%s" % config.APP_VERSION)
        # 恢复上次窗口大小；无记录则用默认尺寸
        _st = uistate.load()
        _geom = str(_st.get("teacher_geometry", ""))
        if re.match(r"^\d{3,4}x\d{3,4}$", _geom):
            self.root.geometry(_geom)
        else:
            self.root.geometry("1180x760")
        # 统一放大全局字体与按钮（高分屏可读性）
        ui_theme.apply(self.root)
        self._init_state = _st

        self.local_server = None        # SigninServer 实例（内嵌）
        self.sock = None                # 作为客户端连接的 socket
        self.username = None
        self._password = None
        self._face_token = None         # 刷脸登录凭证（免密码连接服务器）
        self.connected = False
        self.running = False
        self.resp_queue = queue.Queue()

        self.online = {}                # {student_id: {name, addr, screen_on}}
        self.students = {}
        self.checkins = []
        self.face_checks = []
        self.projects = []
        self.settings = {"arrive_by": config.DEFAULT_ARRIVE_BY,
                         "leave_after": config.DEFAULT_LEAVE_AFTER}
        self.leaves = []
        self._leave_map = {}
        self._checkin_map = {}
        self._stu_filter_map = {"全部学生": ""}
        self._stu_sort = ("sid", False)   # (列, 是否倒序)
        self._ck_sort = ("time", True)
        self.wall_filter = "全部学生"
        self.roster_history = []
        self.faces = {}

        self.watch_windows = {}         # student_id -> WatchWindow
        self.recv_thread = None
        self.heart_thread = None
        self._was_kicked = False        # 被同账号顶号
        self._takeover_tries = 0        # 顶号后自动接管服务器的尝试次数

        # 屏幕墙
        self.wall_active = False
        self.wall_paused = False
        self._page_bodies = {}          # 页签页 -> 内容容器（用于切换动画）
        self.wall_page = None
        self.wall_sids = set()
        self.wall_cells = {}            # sid -> [img_label, name_label, 上次刷新]
        self.wall_photos = {}           # sid -> ImageTk.PhotoImage（复用以提速）
        # 项目表 iid -> 项目 dict
        self._proj_map = {}
        # 已打开的历史明细窗口：{窗口: 刷新函数}（数据变化后自动重载）
        self._history_refresh = {}

        self._build_ui()
        # 恢复上次所在页签
        try:
            idx = int(self._init_state.get("teacher_tab", 0))
            if 0 <= idx < len(self.nb.tabs()):
                self.nb.select(idx)
        except Exception:
            pass
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self._refresh_server_status()

    # ---------- UI ----------
    def _build_ui(self):
        top = ttk.Frame(self.root)
        top.pack(fill="x", padx=10, pady=8)
        self.lbl_srv_status = ttk.Label(top, text="服务器：未启动", foreground="red",
                                        font=("微软雅黑", 11, "bold"))
        self.lbl_srv_status.pack(side="left")
        self.btn_start_srv = ttk.Button(top, text="启动签到服务器",
                                        style="Accent.TButton",
                                        command=self.start_local_server)
        self.btn_start_srv.pack(side="left", padx=8)
        self.btn_stop_srv = ttk.Button(top, text="停止服务器",
                                       style="Danger.TButton",
                                       command=self.stop_local_server,
                                       state="disabled")
        self.btn_stop_srv.pack(side="left")

        ttk.Separator(top, orient="vertical").pack(side="left", fill="y", padx=10)

        ttk.Label(top, text="连接地址：").pack(side="left")
        self.var_conn = tk.StringVar(value="127.0.0.1")
        ttk.Entry(top, textvariable=self.var_conn, width=18).pack(side="left", padx=4)
        self.btn_connect = ttk.Button(top, text="连接", command=self.connect_server,
                                      style="Accent.TButton")
        self.btn_connect.pack(side="left")
        self.btn_disconnect = ttk.Button(top, text="断开", command=self.disconnect,
                                         state="disabled")
        self.btn_disconnect.pack(side="left", padx=4)

        # 第二行：本机地址 + 教师操作按钮
        # （与服务器控制区分行，避免开启服务器后空间不足挤压按钮）
        bar2 = ttk.Frame(self.root)
        bar2.pack(fill="x", padx=10, pady=(0, 4))
        self.lbl_ips = ttk.Label(bar2, text="", foreground="gray")

        # 先排右侧按钮，保证窗口变窄时优先保留按钮完整尺寸
        ttk.Button(bar2, text="发送公告", command=self.send_announce
                   ).pack(side="right")
        ttk.Button(bar2, text="操作日志", command=self.open_log_viewer
                   ).pack(side="right", padx=6)
        ttk.Button(bar2, text="修改密码", command=self.change_teacher_password
                   ).pack(side="right", padx=6)
        self.btn_face_enroll = ttk.Button(
            bar2, text="教师人脸录入", style="Big.TButton",
            command=self.enroll_my_face)
        self.btn_face_enroll.pack(side="right", padx=6)
        self.lbl_ips.pack(side="left")

        # 标签页
        nb = ttk.Notebook(self.root)
        nb.pack(fill="both", expand=True, padx=10, pady=6)
        self.nb = nb

        self._tab_online(nb)
        self._tab_wall(nb)
        self._tab_checkins(nb)
        self._tab_face_checks(nb)
        self._tab_leaves(nb)
        self._tab_projects(nb)
        self._tab_students(nb)
        nb.bind("<<NotebookTabChanged>>", self._on_tab_changed)

        bottom = ttk.Frame(self.root)
        bottom.pack(fill="x", padx=10, pady=4)
        self.lbl_tip = ttk.Label(bottom, text="就绪", foreground="gray")
        self.lbl_tip.pack(side="left")

    def _new_page(self, nb, title):
        """创建页签页：真实页 + 内容容器（便于切换时做滑入动画）"""
        page = ttk.Frame(nb)
        nb.add(page, text=title)
        body = ttk.Frame(page)
        body.place(x=0, y=0, relwidth=1, relheight=1)
        self._page_bodies[page] = body
        return body

    def _tab_online(self, nb):
        f = self._new_page(nb, "在线学生")
        cols = ("sid", "name", "addr", "screen")
        self.tv_online = ttk.Treeview(f, columns=cols, show="headings", height=14)
        for c, t, w in [("sid", "学号", 140), ("name", "姓名", 120),
                        ("addr", "IP 地址", 160), ("screen", "屏幕共享", 120)]:
            self.tv_online.heading(c, text=t)
            self.tv_online.column(c, width=w, anchor="center")
        self.tv_online.pack(fill="both", expand=True, padx=8, pady=6)
        bar = ttk.Frame(f)
        bar.pack(fill="x", padx=8, pady=4)
        ttk.Button(bar, text="查看所选学生屏幕", command=self.watch_selected
                   ).pack(side="left", padx=4)
        ttk.Button(bar, text="发送消息", style="Accent.TButton",
                   command=self.send_private_to_selected).pack(side="left", padx=4)
        ttk.Button(bar, text="立即人脸抽查", command=self.spotcheck_selected
                   ).pack(side="left", padx=4)
        ttk.Button(bar, text="断开所选学生", command=self.kick_selected
                   ).pack(side="left", padx=4)
        ttk.Button(bar, text="刷新在线列表", command=self.refresh_data
                   ).pack(side="left", padx=4)
        ttk.Button(bar, text="手机教师端", command=self.open_mobile_info
                   ).pack(side="left", padx=4)

    def _tab_wall(self, nb):
        f = self._new_page(nb, "屏幕墙")
        self.wall_frame = f
        self.wall_page = f.master      # 用于判断当前页签是否为屏幕墙
        bar = ttk.Frame(f)
        bar.pack(fill="x", padx=8, pady=6)
        self.btn_wall_start = ttk.Button(bar, text="开启全班监视",
                                         command=self.start_wall)
        self.btn_wall_start.pack(side="left", padx=4)
        self.btn_wall_stop = ttk.Button(bar, text="停止监视", command=self.stop_wall,
                                        state="disabled")
        self.btn_wall_stop.pack(side="left", padx=4)
        self.lbl_wall = ttk.Label(bar, text="未开启", foreground="gray")
        self.lbl_wall.pack(side="left", padx=10)
        ttk.Label(bar, text="显示：").pack(side="right")
        self.var_wall_filter = tk.StringVar(value="全部学生")
        self.cb_wall_filter = ttk.Combobox(
            bar, textvariable=self.var_wall_filter, width=20, state="readonly",
            values=["全部学生", "仅异常（未共享屏幕）"])
        self.cb_wall_filter.pack(side="right", padx=4)
        self.cb_wall_filter.bind("<<ComboboxSelected>>",
                                 lambda e: self._on_wall_filter_changed())

        self.wall_canvas = tk.Canvas(f, highlightthickness=0)
        vsb = ttk.Scrollbar(f, orient="vertical", command=self.wall_canvas.yview)
        self.wall_canvas.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y")
        self.wall_canvas.pack(side="left", fill="both", expand=True, padx=8, pady=6)
        self.wall_grid = ttk.Frame(self.wall_canvas)
        self.wall_canvas.create_window((0, 0), window=self.wall_grid, anchor="nw")
        self.wall_grid.bind(
            "<Configure>",
            lambda e: self.wall_canvas.configure(
                scrollregion=self.wall_canvas.bbox("all")))

    def _tab_checkins(self, nb):
        f = self._new_page(nb, "签到记录")
        bar = ttk.Frame(f)
        bar.pack(fill="x", padx=8, pady=6)
        ttk.Label(bar, text="学生：").pack(side="left")
        self.var_stu_filter = tk.StringVar(value="全部学生")
        self.cb_stu_filter = ttk.Combobox(bar, textvariable=self.var_stu_filter,
                                          width=18, values=["全部学生"],
                                          state="readonly")
        self.cb_stu_filter.pack(side="left", padx=4)
        self.cb_stu_filter.bind("<<ComboboxSelected>>",
                                lambda e: self._render_checkins())
        ttk.Label(bar, text="日期：").pack(side="left", padx=(8, 0))
        self.var_date = tk.StringVar(value="全部")
        self.cb_date = ttk.Combobox(bar, textvariable=self.var_date, width=14,
                                    values=["全部"])
        self.cb_date.pack(side="left", padx=4)
        self.cb_date.bind("<<ComboboxSelected>>", lambda e: self._render_checkins())
        ttk.Button(bar, text="导出表格", command=self.export_checkins
                   ).pack(side="left", padx=8)
        ttk.Button(bar, text="刷新", command=self.refresh_data).pack(side="left", padx=4)
        self.lbl_att = ttk.Label(bar, text=self._att_text(),
                                 foreground="#0a7")
        self.lbl_att.pack(side="right", padx=6)

        bar2 = ttk.Frame(f)
        bar2.pack(fill="x", padx=8, pady=(0, 2))
        ttk.Button(bar2, text="历史明细", style="Accent.TButton",
                   command=self.open_student_history).pack(side="left", padx=4)
        ttk.Button(bar2, text="今日未签到名单", command=self.show_absent
                   ).pack(side="left", padx=4)
        ttk.Button(bar2, text="考勤设置", command=self.open_settings
                   ).pack(side="left", padx=4)
        ttk.Button(bar2, text="统计报表", command=self.open_attendance_report
                   ).pack(side="left", padx=4)
        ttk.Button(bar2, text="月度图表", command=self.open_monthly_chart
                   ).pack(side="left", padx=4)
        ttk.Button(bar2, text="删除所选", style="Danger.TButton",
                   command=self.delete_selected_checkins).pack(side="left", padx=4)

        cols = ("time", "sid", "name", "type", "late", "early", "face")
        self.tv_checkins = ttk.Treeview(f, columns=cols, show="headings",
                                        selectmode="extended")
        for c, t, w in [("time", "时间", 165), ("sid", "学号", 125),
                        ("name", "姓名", 105), ("type", "类型", 75),
                        ("late", "迟到", 60), ("early", "早退", 60),
                        ("face", "刷脸", 60)]:
            self.tv_checkins.heading(
                c, text=t, command=lambda col=c: self._sort_checkins(col))
            self.tv_checkins.column(c, width=w, anchor="center")
        self.tv_checkins.pack(fill="both", expand=True, padx=8, pady=6)

    def _tab_face_checks(self, nb):
        f = self._new_page(nb, "人脸抽查")
        bar = ttk.Frame(f)
        bar.pack(fill="x", padx=8, pady=6)
        ttk.Label(bar, text="显示：").pack(side="left")
        self.var_face_check_filter = tk.StringVar(value="全部记录")
        cb = ttk.Combobox(bar, textvariable=self.var_face_check_filter,
                          values=["全部记录", "仅异常", "仅通过"], width=12,
                          state="readonly")
        cb.pack(side="left", padx=4)
        cb.bind("<<ComboboxSelected>>", lambda e: self._render_face_checks())
        ttk.Button(bar, text="刷新", command=self.refresh_data
                   ).pack(side="left", padx=4)
        ttk.Label(bar, text="签到后按随机间隔自动抽查；学生签退后停止",
                  style="Muted.TLabel").pack(side="right", padx=6)
        cols = ("requested", "sid", "name", "status", "detail", "completed")
        self.tv_face_checks = ttk.Treeview(f, columns=cols, show="headings")
        for c, text, width in [
                ("requested", "发起时间", 155), ("sid", "学号", 110),
                ("name", "姓名", 90), ("status", "结果", 100),
                ("detail", "说明", 330), ("completed", "完成时间", 155)]:
            self.tv_face_checks.heading(c, text=text)
            self.tv_face_checks.column(c, width=width, anchor="center")
        self.tv_face_checks.tag_configure("bad", foreground="#c0392b")
        self.tv_face_checks.tag_configure("ok", foreground="#138a36")
        self.tv_face_checks.pack(fill="both", expand=True, padx=8, pady=6)

    def _render_face_checks(self):
        if not hasattr(self, "tv_face_checks"):
            return
        for item in self.tv_face_checks.get_children():
            self.tv_face_checks.delete(item)
        mode = self.var_face_check_filter.get()
        rows = list(reversed(self.face_checks))
        for rec in rows:
            status = rec.get("status", "")
            if mode == "仅异常" and status in ("通过", "待核验", "已取消"):
                continue
            if mode == "仅通过" and status != "通过":
                continue
            tag = "ok" if status == "通过" else (
                "bad" if status not in ("待核验", "已取消") else "")
            self.tv_face_checks.insert("", "end", iid=str(rec.get("id", "")),
                values=(rec.get("requested_at", ""), rec.get("student_id", ""),
                        rec.get("name", ""), status, rec.get("detail", ""),
                        rec.get("completed_at", "")), tags=(tag,))

    def _tab_leaves(self, nb):
        f = self._new_page(nb, "请假管理")
        bar = ttk.Frame(f)
        bar.pack(fill="x", padx=8, pady=6)
        ttk.Button(bar, text="代登记请假", command=self.add_leave_dialog
                   ).pack(side="left", padx=4)
        ttk.Button(bar, text="批准所选",
                   command=lambda: self.review_leave("已批准")
                   ).pack(side="left", padx=4)
        ttk.Button(bar, text="拒绝所选",
                   command=lambda: self.review_leave("已拒绝")
                   ).pack(side="left", padx=4)
        ttk.Button(bar, text="删除所选", style="Danger.TButton",
                   command=self.delete_leave).pack(side="left", padx=4)
        ttk.Button(bar, text="刷新", command=self.refresh_data).pack(side="left")
        self.lbl_leave_tip = ttk.Label(bar, text="", foreground="gray")
        self.lbl_leave_tip.pack(side="right", padx=6)

        cols = ("date", "sid", "name", "reason", "status", "created")
        self.tv_leaves = ttk.Treeview(f, columns=cols, show="headings")
        for c, t, w in [("date", "请假日期", 110), ("sid", "学号", 120),
                        ("name", "姓名", 100), ("reason", "请假原因", 260),
                        ("status", "状态", 90), ("created", "申请时间", 150)]:
            self.tv_leaves.heading(c, text=t)
            self.tv_leaves.column(c, width=w, anchor="w" if c == "reason" else "center")
        self.tv_leaves.pack(fill="both", expand=True, padx=8, pady=6)

    def _tab_projects(self, nb):
        f = self._new_page(nb, "科创项目")
        bar = ttk.Frame(f)
        bar.pack(fill="x", padx=8, pady=6)
        ttk.Button(bar, text="查看 / 点评", command=self.review_selected
                   ).pack(side="left", padx=4)
        ttk.Button(bar, text="导出 CSV", command=self.export_projects).pack(side="left", padx=4)
        ttk.Button(bar, text="删除所选", style="Danger.TButton",
                   command=self.delete_selected_projects).pack(side="left", padx=4)
        ttk.Button(bar, text="刷新", command=self.refresh_data).pack(side="left")
        cols = ("time", "sid", "name", "title", "progress", "status", "desc")
        self.tv_projects = ttk.Treeview(f, columns=cols, show="headings",
                                        selectmode="extended")
        for c, t, w in [("time", "上报时间", 140), ("sid", "学号", 90),
                        ("name", "姓名", 80), ("title", "项目名称", 170),
                        ("progress", "进度", 80), ("status", "评审状态", 90),
                        ("desc", "描述", 260)]:
            self.tv_projects.heading(c, text=t)
            self.tv_projects.column(c, width=w, anchor="w" if c == "desc" else "center")
        self.tv_projects.pack(fill="both", expand=True, padx=8, pady=6)
        self.tv_projects.bind("<Double-1>", lambda e: self.review_selected())

    def _tab_students(self, nb):
        f = self._new_page(nb, "学生档案")

        bar = ttk.Frame(f)
        bar.pack(fill="x", padx=8, pady=6)
        ttk.Label(bar, text="学号：").pack(side="left")
        self.var_new_sid = tk.StringVar()
        ttk.Entry(bar, textvariable=self.var_new_sid, width=16).pack(side="left", padx=4)
        ttk.Label(bar, text="姓名：").pack(side="left", padx=(10, 0))
        self.var_new_name = tk.StringVar()
        ttk.Entry(bar, textvariable=self.var_new_name, width=12).pack(side="left", padx=4)
        ttk.Label(bar, text="密码：").pack(side="left", padx=(10, 0))
        self.var_new_pwd = tk.StringVar()
        ttk.Entry(bar, textvariable=self.var_new_pwd, width=12).pack(side="left", padx=4)
        ttk.Button(bar, text="添加 / 更新学生", command=self.add_student
                   ).pack(side="left", padx=8)
        ttk.Button(bar, text="删除所选学生", command=self.delete_student
                   ).pack(side="left")

        bar2 = ttk.Frame(f)
        bar2.pack(fill="x", padx=8, pady=(0, 4))
        ttk.Label(bar2, text="搜索：").pack(side="left")
        self.var_search = tk.StringVar()
        ent = ttk.Entry(bar2, textvariable=self.var_search, width=22)
        ent.pack(side="left", padx=4)
        ent.bind("<KeyRelease>", lambda e: self._render_students())
        ttk.Button(bar2, text="批量导入", command=self.batch_import
                   ).pack(side="left", padx=8)
        ttk.Button(bar2, text="撤销上一次修改", command=self.undo_roster
                   ).pack(side="left")
        ttk.Button(bar2, text="采集人脸", command=self.enroll_face_selected
                   ).pack(side="left", padx=(8, 0))
        ttk.Button(bar2, text="删除人脸", command=self.delete_face_selected
                   ).pack(side="left", padx=4)
        ttk.Button(bar2, text="重置密码", command=self.reset_student_password
                   ).pack(side="left", padx=4)
        ttk.Button(bar2, text="人脸灵敏度", command=self.face_level_dialog
                   ).pack(side="left", padx=4)
        self.lbl_roster_last = ttk.Label(bar2, text="", foreground="gray")
        self.lbl_roster_last.pack(side="left", padx=8)

        ttk.Label(f, text="说明：仅在此处录入的学生才能登录学生端；密码留空表示不修改（新建时默认 123456），"
                          "密码以加密方式存储，列表中不显示明文。",
                  foreground="gray").pack(anchor="w", padx=10)

        cols = ("sid", "name", "password", "registered", "status", "face")
        self.tv_students = ttk.Treeview(f, columns=cols, show="headings")
        for c, t, w in [("sid", "学号", 130), ("name", "姓名", 110),
                        ("password", "密码", 100),
                        ("registered", "录入时间", 160), ("status", "状态", 80),
                        ("face", "人脸", 105)]:
            self.tv_students.heading(
                c, text=t, command=lambda col=c: self._sort_students(col))
            self.tv_students.column(c, width=w, anchor="center")
        self.tv_students.pack(fill="both", expand=True, padx=8, pady=8)
        self.tv_students.bind("<<TreeviewSelect>>", self._on_student_select)

    # ---------- 考勤日历（周末/节假日） ----------
    def _att_text(self):
        """签到记录页右侧提示：非上课日（周末/法定节假日）显示无需考勤"""
        today = datetime.now().date()
        day_type = config.day_type(
            today, self.settings.get("holidays", []) or [],
            self.settings.get("workdays", []) or [])
        if day_type:
            return "今日为%s（非上课日），无需考勤" % day_type
        return "应到 %s · 离开 %s" % (
            self.settings.get("arrive_by", config.DEFAULT_ARRIVE_BY),
            self.settings.get("leave_after", config.DEFAULT_LEAVE_AFTER))

    # ---------- 服务器控制 ----------
    def _default_port(self):
        if self.local_server is not None and self.local_server.is_running():
            return self.local_server.port
        return config.SERVER_PORT

    def _parse_addr(self, text):
        """支持 'IP' 或 'IP:端口'，返回 (host, port)"""
        text = (text or "").strip() or "127.0.0.1"
        if ":" in text:
            host, port = text.rsplit(":", 1)
            try:
                return host.strip(), int(port)
            except ValueError:
                return text, self._default_port()
        return text, self._default_port()

    def start_local_server(self, silent=False):
        if self.local_server is not None and self.local_server.is_running():
            return
        try:
            self.local_server = server_mod.SigninServer()
            if not self.local_server.start():
                if not silent:
                    messagebox.showerror(
                        "失败",
                        "服务器启动失败：端口 %s 均被占用，请关闭占用程序后重试"
                        % "/".join(str(p)
                                   for p in config.SERVER_PORT_CANDIDATES))
                self.local_server = None
                return
        except Exception as e:
            if not silent:
                messagebox.showerror("失败", "启动异常：%s" % e)
            self.local_server = None
            return
        port = self.local_server.port
        self._refresh_server_status()
        ips = proto.get_local_ips()
        tip = "学生端连接地址：\n" + "\n".join("  %s:%d" % (ip, port) for ip in ips)
        self.lbl_ips.config(text="本机：%s" % (ips[0] if ips else "127.0.0.1"))
        extra = ""
        if port != config.SERVER_PORT:
            extra = "\n\n注意：端口 %d 已被占用，已自动改用 %d。" % (
                config.SERVER_PORT, port)
        if not silent:
            messagebox.showinfo("服务器已启动", tip + extra +
                                "\n\n学生端请在登录界面填写上述地址。")
        # 自动连接本机
        self.var_conn.set("127.0.0.1:%d" % port)

    def stop_local_server(self):
        if self.local_server is None:
            return
        if not messagebox.askyesno("确认", "确定停止签到服务器？所有学生将断开。"):
            return
        if self.connected:
            self.disconnect()
        try:
            self.local_server.stop()
        except Exception:
            pass
        self.local_server = None
        self._refresh_server_status()

    def _refresh_server_status(self):
        running = self.local_server is not None and self.local_server.is_running()
        if running:
            self.lbl_srv_status.config(
                text="● 服务器运行中（端口 %d）" % self.local_server.port,
                foreground="green")
            self.btn_start_srv.config(state="disabled")
            self.btn_stop_srv.config(state="normal")
        else:
            self.lbl_srv_status.config(text="○ 服务器未启动", foreground="red")
            self.btn_start_srv.config(state="normal")
            self.btn_stop_srv.config(state="disabled")

    # ---------- 连接服务器（作为客户端） ----------
    def connect_server(self, silent=False):
        if self.connected:
            return
        addr, port = self._parse_addr(self.var_conn.get())
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(8)
            s.connect((addr, port))
            s.settimeout(None)
            self.sock = s
        except Exception as e:
            if not silent:
                messagebox.showerror("连接失败", str(e))
            self._safe_close()
            return
        # 先启动接收线程，登录响应也走响应队列（避免与推送乱序/抢读）
        self.running = True
        self._drain_queue()
        self.recv_thread = threading.Thread(target=self._recv_loop, daemon=True)
        self.recv_thread.start()
        self.heart_thread = threading.Thread(target=self._heartbeat_loop, daemon=True)
        self.heart_thread.start()
        res = self._request({"type": "teacher_login",
                             "username": self.username,
                             "password": self._password,
                             "face_token": self._face_token})
        if not res or not res.get("ok"):
            self.running = False
            self._safe_close()
            if self._face_token:
                # 凭证失效后不再重复使用，避免反复失败
                self._face_token = None
            if not silent:
                messagebox.showerror(
                    "登录失败", res.get("msg", "未知错误") if res else "无响应")
            return
        self._takeover_tries = 0
        self.connected = True
        self.btn_connect.config(state="disabled")
        self.btn_disconnect.config(state="normal")
        self.lbl_tip.config(text="已连接服务器 %s:%d" % (addr, port))
        self._apply_data(res.get("data", {}))

    def set_credentials(self, username, password, face_token=None):
        self.username = username
        self._password = password
        self._face_token = face_token

    def disconnect(self):
        self.running = False
        self._drain_queue()
        if self.wall_active:
            self.wall_active = False
            self.wall_paused = False
            self.wall_sids = set()
            self.wall_cells = {}
            self.wall_photos = {}
        # 关闭所有监视窗口
        for sid in list(self.watch_windows.keys()):
            try:
                proto.send_msg(self.sock, {"type": "screen_stop", "student_id": sid})
            except Exception:
                pass
            self.watch_windows[sid].win.destroy()
        self.watch_windows.clear()
        self._safe_close()
        self.connected = False
        self.btn_connect.config(state="normal")
        self.btn_disconnect.config(state="disabled")
        self.lbl_tip.config(text="已断开")

    # ---------- 网络线程 ----------
    def _drain_queue(self):
        try:
            while True:
                self.resp_queue.get_nowait()
        except queue.Empty:
            pass

    def _request(self, msg, timeout=10):
        """发送请求并等待响应；推送消息由接收线程单独分发，不会抢占响应。"""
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
            self.root.after(0, self._on_lost)
        except Exception:
            pass

    def _heartbeat_loop(self):
        while self.running:
            try:
                proto.send_msg(self.sock, {"type": "heartbeat"})
            except Exception:
                break
            time.sleep(config.HEARTBEAT_INTERVAL)

    def _on_lost(self):
        if not self.connected:
            return
        self.connected = False
        self.running = False
        self.wall_active = False
        self._safe_close()
        self.btn_connect.config(state="normal")
        self.btn_disconnect.config(state="disabled")
        self.lbl_tip.config(text="连接断开")
        for w in list(self.watch_windows.values()):
            w.lbl_info.config(text="连接已断开", foreground="red")
        if self._was_kicked:
            return
        messagebox.showwarning("提示", "与服务器的连接已断开")
        # 顶号时旧窗口退出会带走内嵌服务器，这里自动接管并重连
        if self._is_local_addr():
            self._takeover_tries = 0
            self.root.after(1500, self._takeover_local_server)

    def _is_local_addr(self):
        try:
            addr, _port = self._parse_addr(self.var_conn.get())
        except Exception:
            return False
        return addr in ("127.0.0.1", "localhost")

    @staticmethod
    def _local_port_busy(port):
        """本机端口是否仍被占用（用于等待旧窗口退出）"""
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(0.3)
        try:
            s.connect(("127.0.0.1", port))
            return True
        except Exception:
            return False
        finally:
            try:
                s.close()
            except Exception:
                pass

    def _takeover_local_server(self):
        """本机连接断开后，若服务器已随旧窗口退出则自动重新启动并连接"""
        if self.connected or self.running or self._was_kicked:
            return
        self._takeover_tries += 1
        try:
            _addr, prev_port = self._parse_addr(self.var_conn.get())
        except Exception:
            prev_port = config.SERVER_PORT
        if self._local_port_busy(prev_port):
            # 旧窗口还没完全退出，稍后重试，避免占用备用端口
            if self._takeover_tries < 12:
                self.root.after(900, self._takeover_local_server)
            return
        if self.local_server is None or not self.local_server.is_running():
            self.start_local_server(silent=True)
        if self.local_server is not None and self.local_server.is_running():
            self.var_conn.set("127.0.0.1:%d" % self.local_server.port)
            self.connect_server(silent=True)
            if self.connected:
                self.lbl_tip.config(text="已自动接管服务器并重新连接")
                return
        if self._takeover_tries < 12:
            self.root.after(900, self._takeover_local_server)

    # ---------- 消息处理 ----------
    def _handle_msg(self, msg):
        mtype = msg.get("type")
        if mtype == "kicked":
            # 同账号在另一窗口登录：本窗口让位并退出
            self._was_kicked = True
            self.connected = False
            self.running = False
            self._safe_close()
            try:
                messagebox.showwarning(
                    "登录失效",
                    msg.get("msg") or "该账号已在另一处登录，本窗口已退出")
            except Exception:
                pass
            try:
                self.on_close(force=True)
            except Exception:
                pass
            return
        if mtype == "data":
            self._apply_data(msg.get("data", {}))
        elif mtype == "online_update":
            self.online = msg.get("online", {})
            self._render_online()
            self._render_students()
            if self.wall_active:
                self._sync_wall()
        elif mtype == "checkin_event":
            rec = msg.get("record", {})
            self.checkins.append(rec)
            self._update_date_filter()
            self._render_students()
        elif mtype == "face_check_event":
            rec = msg.get("record", {})
            rid = str(rec.get("id", ""))
            for i, old in enumerate(self.face_checks):
                if str(old.get("id", "")) == rid:
                    self.face_checks[i] = rec
                    break
            else:
                self.face_checks.append(rec)
            self._render_face_checks()
            if msg.get("finished") and rec.get("status") not in ("通过", "已取消"):
                self.lbl_tip.config(text="人脸抽查异常：%s（%s）%s" % (
                    rec.get("name", ""), rec.get("student_id", ""),
                    rec.get("status", "")))
                messagebox.showwarning(
                    "人脸抽查异常", "%s（%s）\n结果：%s\n%s" % (
                        rec.get("name", ""), rec.get("student_id", ""),
                        rec.get("status", ""), rec.get("detail", "")),
                    parent=self.root)
        elif mtype == "project_event":
            proj = msg.get("project", {})
            self.projects.append(proj)
            self._render_projects()
            self._render_students()
        elif mtype == "project_update":
            proj = msg.get("project", {})
            for i, p in enumerate(self.projects):
                if (p.get("student_id") == proj.get("student_id")
                        and p.get("time") == proj.get("time")):
                    self.projects[i] = proj
                    break
            self._render_projects()
        elif mtype == "screen_frame":
            sid = msg.get("student_id")
            w = self.watch_windows.get(sid)
            if w:
                w.update_frame(msg.get("frame", ""))
            if self.wall_active:
                self._update_wall_cell(sid, msg.get("frame", ""))
        elif mtype == "screen_offline":
            sid = msg.get("student_id")
            w = self.watch_windows.get(sid)
            if w:
                w.lbl_info.config(text="学生已下线", foreground="red")
            cell = self.wall_cells.get(sid)
            if cell:
                cell[0].config(image="", text="已下线", bg="#3a1f1f", fg="#f88")

    def _apply_data(self, data):
        self.students = data.get("students", {})
        self.checkins = data.get("checkins", [])
        self.face_checks = data.get("face_checks", [])
        self.projects = data.get("projects", [])
        self.settings = data.get("settings", self.settings)
        self.leaves = data.get("leaves", [])
        self.roster_history = data.get("roster_history", [])
        self.faces = data.get("faces", {})
        self.online = data.get("online", {})
        self._render_online()
        self._render_checkins()
        self._render_face_checks()
        self._render_leaves()
        self._render_projects()
        self._render_students()
        self._update_date_filter()
        try:
            self.lbl_att.config(text=self._att_text())
        except Exception:
            pass
        try:
            if self.roster_history:
                last = self.roster_history[-1]
                self.lbl_roster_last.config(
                    text="上次修改：%s  %s" % (last.get("time", ""),
                                            last.get("action", "")))
            else:
                self.lbl_roster_last.config(text="暂无档案修改记录")
        except Exception:
            pass
        # 历史明细窗口打开时，数据变化（如删除签到记录）后自动刷新
        for loader in list(self._history_refresh.values()):
            try:
                loader()
            except Exception:
                pass

    def _update_date_filter(self):
        dates = sorted({str(r.get("time", ""))[:10] for r in self.checkins}, reverse=True)
        vals = ["全部"] + dates
        self.cb_date.config(values=vals)
        if self.var_date.get() not in vals:
            self.var_date.set("全部")
        # 学生筛选下拉：保留已选学生，新增学生自动出现
        self._stu_filter_map = {"全部学生": ""}
        labels = ["全部学生"]
        for sid, info in sorted(self.students.items(), key=lambda kv: str(kv[0])):
            lab = "%s  %s" % (sid, info.get("name", ""))
            labels.append(lab)
            self._stu_filter_map[lab] = sid
        cur = self.var_stu_filter.get()
        self.cb_stu_filter.config(values=labels)
        if cur not in self._stu_filter_map:
            cur = "全部学生"
        self.var_stu_filter.set(cur)
        self._render_checkins()

    # ---------- 渲染 ----------
    def _render_online(self):
        for i in self.tv_online.get_children():
            self.tv_online.delete(i)
        for sid, info in self.online.items():
            self.tv_online.insert("", "end", iid=sid,
                                  values=(sid, info.get("name", ""),
                                          info.get("addr", ""),
                                          "共享中" if info.get("screen_on") else "—"))
        ui_theme.zebra(self.tv_online)

    def _sort_checkins(self, col):
        if self._ck_sort[0] == col:
            self._ck_sort = (col, not self._ck_sort[1])
        else:
            self._ck_sort = (col, False)
        self._render_checkins()

    def _sort_students(self, col):
        if self._stu_sort[0] == col:
            self._stu_sort = (col, not self._stu_sort[1])
        else:
            self._stu_sort = (col, False)
        self._render_students()

    def _render_checkins(self):
        for i in self.tv_checkins.get_children():
            self.tv_checkins.delete(i)
        self._checkin_map = {}
        d = self.var_date.get()
        sid_filter = getattr(self, "_stu_filter_map", {}).get(
            self.var_stu_filter.get(), "")
        col, rev = self._ck_sort

        def _key(r):
            if col == "time":
                return str(r.get("time", ""))
            if col == "sid":
                return str(r.get("student_id", ""))
            if col == "name":
                return str(r.get("name", ""))
            if col == "type":
                return str(r.get("type", ""))
            if col == "late":
                return bool(r.get("late"))
            if col == "early":
                return bool(r.get("early"))
            if col == "face":
                return bool(r.get("face_verified"))
            return str(r.get("time", ""))

        rows = sorted(self.checkins, key=_key, reverse=rev)
        idx = 0
        for r in rows:
            if d != "全部" and not str(r.get("time", "")).startswith(d):
                continue
            if sid_filter and str(r.get("student_id", "")) != sid_filter:
                continue
            typ = "签到" if r.get("type") == "in" else "签退"
            iid = "c%d" % idx
            idx += 1
            self._checkin_map[iid] = r
            self.tv_checkins.insert(iid=iid, parent="", index="end",
                                    values=(r.get("time", ""), r.get("student_id", ""),
                                            r.get("name", ""), typ,
                                            "是" if r.get("late") else "",
                                            "是" if r.get("early") else "",
                                            "是" if r.get("face_verified") else ""))
        ui_theme.zebra(self.tv_checkins)

    def delete_selected_checkins(self):
        if not self.connected:
            messagebox.showwarning("提示", "请先连接服务器")
            return
        sel = self.tv_checkins.selection()
        if not sel:
            messagebox.showinfo("提示", "请先在列表中选择要删除的签到记录（按住 Ctrl 可多选）")
            return
        recs = [self._checkin_map[i] for i in sel if i in self._checkin_map]
        if not recs:
            return
        if not messagebox.askyesno(
                "确认删除", "确定删除选中的 %d 条签到记录？删除后不可恢复。"
                % len(recs)):
            return
        res = self._request({"type": "checkin_delete", "records": [
            {"student_id": r.get("student_id", ""),
             "time": r.get("time", ""), "type": r.get("type", "")}
            for r in recs]})
        if res and res.get("ok"):
            self.lbl_tip.config(text=res.get("msg", "已删除"))
        else:
            messagebox.showerror("失败",
                                 res.get("msg", "删除失败") if res else "无响应")

    def delete_selected_projects(self):
        if not self.connected:
            messagebox.showwarning("提示", "请先连接服务器")
            return
        sel = self.tv_projects.selection()
        if not sel:
            messagebox.showinfo("提示", "请先在列表中选择要删除的项目记录（按住 Ctrl 可多选）")
            return
        recs = [self._proj_map[i] for i in sel if i in self._proj_map]
        if not recs:
            return
        if not messagebox.askyesno(
                "确认删除", "确定删除选中的 %d 条项目上报记录？删除后不可恢复。"
                % len(recs)):
            return
        res = self._request({"type": "project_delete", "records": [
            {"student_id": r.get("student_id", ""),
             "time": r.get("time", ""), "title": r.get("title", "")}
            for r in recs]})
        if res and res.get("ok"):
            self.lbl_tip.config(text=res.get("msg", "已删除"))
        else:
            messagebox.showerror("失败",
                                 res.get("msg", "删除失败") if res else "无响应")

    def _render_leaves(self):
        for i in self.tv_leaves.get_children():
            self.tv_leaves.delete(i)
        self._leave_map = {}
        rows = sorted(self.leaves,
                      key=lambda x: (x.get("date", ""), x.get("created", "")),
                      reverse=True)
        for lv in rows:
            iid = "l%d" % lv.get("id", 0)
            self._leave_map[iid] = lv
            self.tv_leaves.insert(iid=iid, parent="", index="end",
                                  values=(lv.get("date", ""), lv.get("student_id", ""),
                                          lv.get("name", ""), lv.get("reason", ""),
                                          lv.get("status", ""), lv.get("created", "")))
        ui_theme.zebra(self.tv_leaves)
        pending = sum(1 for x in self.leaves if x.get("status") == "待批准")
        try:
            self.lbl_leave_tip.config(text="待批准：%d 条" % pending)
        except Exception:
            pass

    def _render_projects(self):
        for i in self.tv_projects.get_children():
            self.tv_projects.delete(i)
        self._proj_map = {}
        rows = sorted(self.projects, key=lambda r: r.get("time", ""), reverse=True)
        for idx, p in enumerate(rows):
            iid = "p%d" % idx
            self._proj_map[iid] = p
            self.tv_projects.insert(iid=iid, parent="", index="end",
                                    values=(p.get("time", ""), p.get("student_id", ""),
                                            p.get("name", ""), p.get("title", ""),
                                            p.get("progress", ""),
                                            p.get("status", "待评审"),
                                            p.get("desc", "")))
        ui_theme.zebra(self.tv_projects)

    def _render_students(self):
        for i in self.tv_students.get_children():
            self.tv_students.delete(i)
        kw = ""
        try:
            kw = self.var_search.get().strip().lower()
        except Exception:
            pass
        col, rev = self._stu_sort

        def _stu_key(item):
            sid, info = item
            if col == "sid":
                return str(sid)
            if col == "name":
                return str(info.get("name", ""))
            if col == "password":
                return bool(info.get("has_password"))
            if col == "registered":
                return str(info.get("registered", ""))
            if col == "status":
                return 1 if sid in self.online else 0
            if col == "face":
                return self.faces.get(sid, 0)
            return str(sid)

        for sid, info in sorted(self.students.items(), key=_stu_key, reverse=rev):
            if kw and kw not in sid.lower() and kw not in info.get("name", "").lower():
                continue
            self.tv_students.insert("", "end", iid=sid,
                                    values=(sid, info.get("name", ""),
                                            "已设置" if info.get("has_password")
                                            else "未设置",
                                            info.get("registered", ""),
                                            "在线" if sid in self.online else "离线",
                                            ("已录入 %d 张" % self.faces[sid])
                                            if sid in self.faces else "未录入"))
        ui_theme.zebra(self.tv_students)

    # ---------- 操作 ----------
    def _selected_sid(self):
        sel = self.tv_online.selection()
        if not sel:
            messagebox.showinfo("提示", "请先在在线学生列表中选择一名学生")
            return None
        return sel[0]

    def open_mobile_info(self):
        if not (self.local_server and self.local_server.is_running()
                and self.local_server.mobile_web is not None
                and self.local_server.mobile_web.is_running()):
            messagebox.showinfo(
                "手机教师端", "请先在本机启动签到服务器，手机网页会随服务器一起启动。\n"
                             "若连接的是其他电脑上的服务器，请在该电脑教师端查看手机入口。")
            return
        port = self.local_server.mobile_web.port
        ips = proto.get_local_ips() or ["127.0.0.1"]
        urls = ["http://%s:%d/" % (ip, port) for ip in ips]
        win = tk.Toplevel(self.root)
        win.title("手机教师端入口")
        win.geometry("560x330")
        ttk.Label(win, text="手机与教师电脑连接同一 Wi-Fi，用浏览器打开：",
                  font=("微软雅黑", 11, "bold"), wraplength=520,
                  justify="left").pack(anchor="w", padx=18, pady=(18, 10))
        var_url = tk.StringVar(value=urls[0])
        ttk.Combobox(win, textvariable=var_url, values=urls, state="readonly",
                     width=52).pack(padx=18, fill="x")
        ttk.Label(win, text="手机端使用教师账号登录，可管理在线学生、考勤记录、人脸抽查、"
                            "请假、科创项目、学生档案和考勤设置。\n"
                            "手机登录不会把电脑教师端顶下线。可在浏览器菜单中选择“添加到主屏幕”。"
                            "若无法访问，请允许程序通过 Windows 防火墙。",
                  style="Muted.TLabel", wraplength=520, justify="left"
                  ).pack(anchor="w", padx=18, pady=14)

        def copy_url():
            self.root.clipboard_clear()
            self.root.clipboard_append(var_url.get())
            self.lbl_tip.config(text="手机端地址已复制")

        bar = ttk.Frame(win)
        bar.pack(fill="x", padx=18, pady=6)
        ttk.Button(bar, text="复制地址", style="Accent.TButton",
                   command=copy_url).pack(side="left")
        ttk.Button(bar, text="本机打开预览",
                   command=lambda: webbrowser.open(var_url.get())
                   ).pack(side="left", padx=8)
        ttk.Button(bar, text="关闭", command=win.destroy).pack(side="right")

    def spotcheck_selected(self):
        if not self.connected:
            messagebox.showwarning("提示", "请先连接服务器")
            return
        sid = self._selected_sid()
        if not sid:
            return
        res = self._request({"type": "spotcheck_now", "student_id": sid})
        if res and res.get("ok"):
            self.lbl_tip.config(text=res.get("msg", "已发起人脸抽查"))
        else:
            messagebox.showwarning(
                "无法抽查", res.get("msg", "操作失败") if res else "无响应")

    def watch_selected(self):
        sid = self._selected_sid()
        if sid:
            self._watch_student(sid)

    def _watch_student(self, sid):
        if not self.connected:
            messagebox.showwarning("提示", "请先连接服务器")
            return
        if Image is None:
            messagebox.showerror("错误", "未安装 Pillow，无法显示屏幕画面")
            return
        if sid in self.watch_windows:
            self.watch_windows[sid].win.lift()
            return
        res = self._request({"type": "screen_start", "student_id": sid,
                             "mode": "full"})
        if not self.running:
            return
        if not res or not res.get("ok"):
            messagebox.showerror("失败", res.get("msg", "请求失败") if res else "无响应")
            return
        name = self.online.get(sid, {}).get("name", sid)
        w = WatchWindow(self.root, sid, name, self._on_watch_closed)
        self.watch_windows[sid] = w

    # ---------- 屏幕墙 ----------
    def start_wall(self):
        if not self.connected:
            messagebox.showwarning("提示", "请先连接服务器")
            return
        if Image is None:
            messagebox.showerror("错误", "未安装 Pillow，无法显示画面")
            return
        self.wall_active = True
        self.wall_paused = False
        self.wall_photos = {}
        self.wall_sids = set(self.online.keys())
        for sid in self.wall_sids:
            try:
                proto.send_msg(self.sock, {"type": "screen_start",
                                           "student_id": sid, "mode": "thumb"})
            except Exception:
                pass
        self._build_wall_grid()
        self.btn_wall_start.config(state="disabled")
        self.btn_wall_stop.config(state="normal")
        self.lbl_wall.config(text="监控中：%d 人" % len(self.wall_sids),
                             foreground="green")

    def stop_wall(self):
        if not self.wall_active:
            return
        self.wall_active = False
        self.wall_paused = False
        for sid in list(self.wall_sids):
            if sid in self.watch_windows:
                continue  # 单独放大窗口仍在看的，不断开
            try:
                proto.send_msg(self.sock, {"type": "screen_stop",
                                           "student_id": sid, "mode": "thumb"})
            except Exception:
                pass
        self.wall_sids = set()
        self.wall_cells = {}
        self.wall_photos = {}
        for w in self.wall_grid.winfo_children():
            w.destroy()
        self.btn_wall_start.config(state="normal")
        self.btn_wall_stop.config(state="disabled")
        self.lbl_wall.config(text="未开启", foreground="gray")

    def _on_tab_changed(self, event=None):
        """板块切换：播放滑入动画；切离屏幕墙时暂停取流，切回时恢复"""
        self._animate_current_page()
        try:
            uistate.set_value("teacher_tab", self.nb.index(self.nb.select()))
        except Exception:
            pass
        if not self.wall_active:
            return
        try:
            is_wall = self.nb.select() == str(self.wall_page)
        except Exception:
            return
        if is_wall and self.wall_paused:
            self._wall_resume()
        elif not is_wall and not self.wall_paused:
            self._wall_pause()

    def _animate_current_page(self):
        """当前页内容从下方轻微滑入"""
        try:
            page = self.nb.nametowidget(self.nb.select())
            body = self._page_bodies.get(page)
            if body is not None:
                ui_theme.slide_in(body, offset=16)
        except Exception:
            pass

    def _wall_pause(self):
        self.wall_paused = True
        for sid in list(self.wall_sids):
            if sid in self.watch_windows:
                continue
            try:
                proto.send_msg(self.sock, {"type": "screen_stop",
                                           "student_id": sid, "mode": "thumb"})
            except Exception:
                pass
        self.lbl_wall.config(text="已暂停（切回本页自动恢复）", foreground="orange")

    def _wall_resume(self):
        self.wall_paused = False
        for sid in self.wall_sids:
            if sid in self.watch_windows:
                continue
            try:
                proto.send_msg(self.sock, {"type": "screen_start",
                                           "student_id": sid, "mode": "thumb"})
            except Exception:
                pass
        self.lbl_wall.config(text="监控中：%d 人" % len(self.wall_sids),
                             foreground="green")

    def _sync_wall(self):
        """在线列表变化时，同步订阅与网格"""
        if not self.wall_active:
            return
        new_sids = set(self.online.keys())
        if not self.wall_paused:
            for sid in new_sids - self.wall_sids:
                try:
                    proto.send_msg(self.sock, {"type": "screen_start",
                                               "student_id": sid, "mode": "thumb"})
                except Exception:
                    pass
        self.wall_sids = new_sids
        for sid in list(self.wall_photos.keys()):
            if sid not in new_sids:
                self.wall_photos.pop(sid, None)
        self._build_wall_grid()
        if self.wall_paused:
            self.lbl_wall.config(text="已暂停（切回本页自动恢复）", foreground="orange")
        else:
            self.lbl_wall.config(text="监控中：%d 人" % len(self.wall_sids),
                                 foreground="green")

    def _on_wall_filter_changed(self):
        self.wall_filter = self.var_wall_filter.get()
        if self.wall_active:
            self._build_wall_grid()

    def _build_wall_grid(self):
        for w in self.wall_grid.winfo_children():
            w.destroy()
        self.wall_cells = {}
        sids = sorted(self.wall_sids)
        if self.wall_filter.startswith("仅异常"):
            sids = [sid for sid in sids
                    if not self.online.get(sid, {}).get("screen_on")]
        if not sids:
            text = ("当前没有在线学生" if not self.wall_sids
                    else "当前没有符合筛选条件的学生")
            ttk.Label(self.wall_grid, text=text,
                      foreground="gray").grid(row=0, column=0, padx=20, pady=20)
            return
        blank = None
        cols = 4
        for i, sid in enumerate(sids):
            cell = ttk.Frame(self.wall_grid, relief="groove", borderwidth=1)
            cell.grid(row=i // cols, column=i % cols, padx=5, pady=5, sticky="n")
            photo = self.wall_photos.get(sid)
            if photo is None:
                if blank is None:
                    blank = Image.new("RGB", (WALL_THUMB_W, WALL_THUMB_H),
                                      (28, 28, 28))
                photo = ImageTk.PhotoImage(blank)
                self.wall_photos[sid] = photo
            img = tk.Label(cell, image=photo, bg="#000")
            img.pack()
            img.bind("<Button-1>", lambda e, s=sid: self._watch_student(s))
            name = ttk.Label(cell, text="%s  %s" % (
                sid, self.online.get(sid, {}).get("name", "")))
            name.pack(pady=(2, 4))
            # [图像Label, 姓名Label, 上次刷新时间]；图像对象存于 wall_photos
            self.wall_cells[sid] = [img, name, 0.0]

    def _update_wall_cell(self, sid, frame_b64):
        cell = self.wall_cells.get(sid)
        if not cell or Image is None:
            return
        now = time.time()
        # 自适应限流：人数越多，单格刷新间隔越长，避免高负载拖慢界面
        n = len(self.wall_cells)
        min_interval = 0.3 if n <= 9 else (0.6 if n <= 16 else 1.0)
        if now - cell[2] < min_interval:
            return
        cell[2] = now
        try:
            raw = base64.b64decode(frame_b64)
            img = Image.open(io.BytesIO(raw))
            # draft 让 JPEG 直接以缩小尺寸解码，是缩略图最省 CPU 的方式
            img.draft("RGB", (WALL_THUMB_W * 2, WALL_THUMB_H * 2))
            img = img.convert("RGB")
            img.thumbnail((WALL_THUMB_W, WALL_THUMB_H), Image.BILINEAR)
            canvas_img = Image.new("RGB", (WALL_THUMB_W, WALL_THUMB_H), (0, 0, 0))
            canvas_img.paste(img, ((WALL_THUMB_W - img.width) // 2,
                                   (WALL_THUMB_H - img.height) // 2))
            photo = self.wall_photos.get(sid)
            if photo is None:
                self.wall_photos[sid] = ImageTk.PhotoImage(canvas_img)
                cell[0].config(image=self.wall_photos[sid], text="", bg="#000")
            else:
                photo.paste(canvas_img)  # 复用同一 PhotoImage，避免反复创建对象
        except Exception:
            pass

    # ---------- 未签到名单 ----------
    def show_absent(self):
        if not self.students:
            messagebox.showinfo("提示", "还没有学生资料")
            return
        today = datetime.now().strftime("%Y-%m-%d")
        today_d = datetime.now().date()
        day_type = config.day_type(
            today_d, self.settings.get("holidays", []) or [],
            self.settings.get("workdays", []) or [])
        if day_type:
            messagebox.showinfo(
                "提示", "今天（%s）是%s（非上课日），无需签到" % (today, day_type))
            return
        signed = {r.get("student_id") for r in self.checkins
                  if r.get("type") == "in"
                  and str(r.get("time", "")).startswith(today)}
        leave_today = {lv.get("student_id"): lv for lv in self.leaves
                       if lv.get("date") == today and lv.get("status") == "已批准"}
        absent = sorted((sid, info.get("name", "")) for sid, info in
                        self.students.items()
                        if sid not in signed and sid not in leave_today)
        win = tk.Toplevel(self.root)
        win.title("今日未签到名单（%s）" % today)
        win.geometry("400x460")
        ttk.Label(win, text="未签到：%d 人 · 请假：%d 人 · 共 %d 人" % (
            len(absent), len(leave_today), len(self.students)),
            font=("微软雅黑", 11, "bold")).pack(anchor="w", padx=12, pady=8)
        txt = tk.Text(win, height=16)
        txt.pack(fill="both", expand=True, padx=10)
        lines = []
        if absent:
            lines.append("【未签到】")
            lines += ["%s  %s" % (sid, name) for sid, name in absent]
        else:
            lines.append("全部学生均已签到或请假")
        if leave_today:
            lines.append("")
            lines.append("【今日请假】")
            for sid, lv in sorted(leave_today.items()):
                lines.append("%s  %s%s" % (sid, lv.get("name", ""),
                                           ("（%s）" % lv["reason"]) if lv.get("reason") else ""))
        txt.insert("1.0", "\n".join(lines))
        txt.config(state="disabled")

        def copy_list():
            self.root.clipboard_clear()
            self.root.clipboard_append(
                "\n".join("%s\t%s" % (sid, name) for sid, name in absent))
            messagebox.showinfo("已复制", "未签到名单已复制到剪贴板")

        bar = ttk.Frame(win)
        bar.pack(fill="x", padx=10, pady=8)
        ttk.Button(bar, text="复制未签到名单", command=copy_list).pack(side="left")
        ttk.Button(bar, text="关闭", command=win.destroy).pack(side="right")

    # ---------- 考勤设置 ----------
    def open_settings(self):
        if not self.connected:
            messagebox.showwarning("提示", "请先启动并连接服务器")
            return
        win = tk.Toplevel(self.root)
        win.title("考勤设置")
        win.geometry("540x800")
        ttk.Label(win, text="应到时间（之后签到记为迟到）：").pack(anchor="w", padx=16, pady=(14, 2))
        var_a = tk.StringVar(value=self.settings.get("arrive_by", "09:00"))
        ttk.Entry(win, textvariable=var_a, width=12).pack(anchor="w", padx=16)
        ttk.Label(win, text="离开时间（之前签退记为早退）：").pack(anchor="w", padx=16, pady=(8, 2))
        var_l = tk.StringVar(value=self.settings.get("leave_after", "17:00"))
        ttk.Entry(win, textvariable=var_l, width=12).pack(anchor="w", padx=16)
        ttk.Label(win, text="格式 HH:MM，例如 09:00、17:30",
                  style="Muted.TLabel").pack(anchor="w", padx=16, pady=(4, 0))

        var_live = tk.BooleanVar(
            value=bool(self.settings.get("face_liveness", True)))
        ttk.Checkbutton(win, text="刷脸签到/签退时校验活体动作（防照片、屏幕翻拍代打卡）",
                        variable=var_live).pack(anchor="w", padx=14, pady=(10, 2))

        var_spot = tk.BooleanVar(
            value=bool(self.settings.get("face_spotcheck", True)))
        ttk.Checkbutton(
            win, text="签到后启用不定时人脸抽查（签退后自动停止）",
            variable=var_spot).pack(anchor="w", padx=14, pady=(8, 2))
        spot_bar = ttk.Frame(win)
        spot_bar.pack(anchor="w", padx=16, pady=(0, 2))
        ttk.Label(spot_bar, text="随机间隔：").pack(side="left")
        var_spot_min = tk.StringVar(value=str(self.settings.get(
            "spotcheck_min_minutes", config.SPOTCHECK_MIN_MINUTES)))
        var_spot_max = tk.StringVar(value=str(self.settings.get(
            "spotcheck_max_minutes", config.SPOTCHECK_MAX_MINUTES)))
        ttk.Spinbox(spot_bar, from_=1, to=180, width=5,
                    textvariable=var_spot_min).pack(side="left", padx=(2, 4))
        ttk.Label(spot_bar, text="至").pack(side="left")
        ttk.Spinbox(spot_bar, from_=1, to=180, width=5,
                    textvariable=var_spot_max).pack(side="left", padx=4)
        ttk.Label(spot_bar, text="分钟，每次限时 90 秒").pack(side="left")
        ttk.Label(win, text="未通过、超时、离线或未录入人脸会记录并实时提醒教师。",
                  style="Muted.TLabel", wraplength=490, justify="left"
                  ).pack(anchor="w", padx=16)

        ttk.Label(win, text="节假日（非上课日，每行一个，格式 YYYY-MM-DD）："
                  ).pack(anchor="w", padx=16, pady=(8, 2))
        ttk.Label(win, text="周末和法定节假日已内置自动识别（国务院 2026、2027 年"
                            "放假安排）；下方仅需补充额外的校历假日或自定义调休，"
                            "自定义优先于内置。",
                  style="Muted.TLabel", wraplength=480, justify="left"
                  ).pack(anchor="w", padx=16)
        txt_hol = tk.Text(win, height=5)
        txt_hol.pack(fill="x", padx=16)
        txt_hol.insert("1.0", "\n".join(self.settings.get("holidays", []) or []))
        ttk.Label(win, text="调休上班日（周末需上课，每行一个，格式 YYYY-MM-DD）："
                  ).pack(anchor="w", padx=16, pady=(8, 2))
        txt_wd = tk.Text(win, height=4)
        txt_wd.pack(fill="x", padx=16)
        txt_wd.insert("1.0", "\n".join(self.settings.get("workdays", []) or []))

        def _lines(widget):
            return [x.strip() for x in widget.get("1.0", "end").splitlines()
                    if x.strip()]

        def save():
            res = self._request({
                "type": "save_settings",
                "arrive_by": var_a.get().strip(),
                "leave_after": var_l.get().strip(),
                "holidays": _lines(txt_hol),
                "workdays": _lines(txt_wd),
                "face_liveness": bool(var_live.get()),
                "face_spotcheck": bool(var_spot.get()),
                "spotcheck_min_minutes": var_spot_min.get().strip(),
                "spotcheck_max_minutes": var_spot_max.get().strip()})
            if res and res.get("ok"):
                win.destroy()
                self.lbl_tip.config(text=res.get("msg", "已保存"))
            else:
                messagebox.showerror("失败",
                                     res.get("msg", "保存失败") if res else "无响应",
                                     parent=win)

        bar = ttk.Frame(win)
        bar.pack(fill="x", padx=16, pady=14)
        ttk.Button(bar, text="保存", command=save).pack(side="left")
        ttk.Button(bar, text="取消", command=win.destroy).pack(side="right")

    # ---------- 请假管理 ----------
    def add_leave_dialog(self):
        if not self.connected:
            messagebox.showwarning("提示", "请先启动并连接服务器")
            return
        if not self.students:
            messagebox.showinfo("提示", "还没有学生资料，请先在「学生档案」中录入")
            return
        win = tk.Toplevel(self.root)
        win.title("代登记请假")
        win.geometry("420x330")
        ttk.Label(win, text="学生：").pack(anchor="w", padx=16, pady=(14, 2))
        names = ["%s  %s" % (sid, info.get("name", ""))
                 for sid, info in sorted(self.students.items())]
        var_stu = tk.StringVar()
        ttk.Combobox(win, textvariable=var_stu, values=names, width=28,
                     state="readonly").pack(anchor="w", padx=16)
        ttk.Label(win, text="请假日期（YYYY-MM-DD）：").pack(anchor="w", padx=16, pady=(10, 2))
        var_date = tk.StringVar(value=datetime.now().strftime("%Y-%m-%d"))
        ttk.Entry(win, textvariable=var_date, width=16).pack(anchor="w", padx=16)
        ttk.Label(win, text="请假原因：").pack(anchor="w", padx=16, pady=(10, 2))
        txt = tk.Text(win, height=4)
        txt.pack(fill="x", padx=16)

        def save():
            label = var_stu.get().strip()
            if not label:
                messagebox.showwarning("提示", "请选择学生", parent=win)
                return
            sid = label.split("  ")[0]
            date = var_date.get().strip()
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
                messagebox.showwarning("提示", "日期格式应为 YYYY-MM-DD", parent=win)
                return
            res = self._request({"type": "leave_add", "student_id": sid,
                                 "date": date,
                                 "reason": txt.get("1.0", "end").strip()})
            if res and res.get("ok"):
                win.destroy()
                self.lbl_leave_tip.config(text=res.get("msg", "已登记"))
            else:
                messagebox.showerror("失败",
                                     res.get("msg", "登记失败") if res else "无响应",
                                     parent=win)

        bar = ttk.Frame(win)
        bar.pack(fill="x", padx=16, pady=10)
        ttk.Button(bar, text="登记", command=save).pack(side="left")
        ttk.Button(bar, text="取消", command=win.destroy).pack(side="right")

    def _selected_leave(self):
        sel = self.tv_leaves.selection()
        if not sel:
            messagebox.showinfo("提示", "请先在请假列表中选择一条记录")
            return None
        return self._leave_map.get(sel[0])

    def review_leave(self, status):
        lv = self._selected_leave()
        if not lv:
            return
        if not messagebox.askyesno("确认", "确定将 %s（%s）的请假标记为「%s」？" % (
                lv.get("name", ""), lv.get("date", ""), status)):
            return
        res = self._request({"type": "leave_review", "leave_id": lv.get("id"),
                             "status": status})
        if res and res.get("ok"):
            self.lbl_leave_tip.config(text=res.get("msg", "已处理"))
        else:
            messagebox.showerror("失败", res.get("msg", "操作失败") if res else "无响应")

    def delete_leave(self):
        lv = self._selected_leave()
        if not lv:
            return
        if not messagebox.askyesno("确认", "确定删除 %s（%s）的请假记录？" % (
                lv.get("name", ""), lv.get("date", ""))):
            return
        res = self._request({"type": "leave_delete", "leave_id": lv.get("id")})
        if res and res.get("ok"):
            self.lbl_leave_tip.config(text=res.get("msg", "已删除"))
        else:
            messagebox.showerror("失败", res.get("msg", "删除失败") if res else "无响应")

    # ---------- 公告 ----------
    def send_announce(self):
        if not self.connected:
            messagebox.showwarning("提示", "请先连接服务器")
            return
        win = tk.Toplevel(self.root)
        win.title("发送公告")
        win.geometry("440x240")
        ttk.Label(win, text="公告内容将实时弹窗显示在所有在线学生端："
                  ).pack(anchor="w", padx=10, pady=(10, 4))
        txt = tk.Text(win, height=6)
        txt.pack(fill="both", expand=True, padx=10)

        def send():
            text = txt.get("1.0", "end").strip()
            if not text:
                messagebox.showwarning("提示", "请输入公告内容", parent=win)
                return
            res = self._request({"type": "announce", "text": text})
            if res and res.get("ok"):
                win.destroy()
                self.lbl_tip.config(text=res.get("msg", "公告已发送"))
            else:
                messagebox.showerror("失败",
                                     res.get("msg", "发送失败") if res else "无响应",
                                     parent=win)

        bar = ttk.Frame(win)
        bar.pack(fill="x", padx=10, pady=8)
        ttk.Button(bar, text="发送", command=send).pack(side="left")
        ttk.Button(bar, text="取消", command=win.destroy).pack(side="right")

    # ---------- 私信单个学生 ----------
    def send_private_to_selected(self):
        if not self.connected:
            messagebox.showwarning("提示", "请先连接服务器")
            return
        students = sorted(self.students.items())
        if not students:
            messagebox.showinfo("提示", "还没有学生资料，请先在「学生档案」中录入")
            return
        # 可选任意已录入学生：在线的实时弹窗，离线的进入离线留言队列
        labels = []
        sid_by_label = {}
        for sid, info in students:
            status = "在线" if sid in self.online else "离线"
            lab = "%s  %s（%s）" % (sid, info.get("name", ""), status)
            labels.append(lab)
            sid_by_label[lab] = sid
        sel = self.tv_online.selection()
        init_label = labels[0]
        if sel and sel[0] in self.students:
            for lab, s in sid_by_label.items():
                if s == sel[0]:
                    init_label = lab
                    break

        win = tk.Toplevel(self.root)
        win.title("发送消息给学生")
        win.geometry("460x320")
        top = ttk.Frame(win)
        top.pack(fill="x", padx=10, pady=(10, 4))
        ttk.Label(top, text="接收学生：").pack(side="left")
        var_stu = tk.StringVar(value=init_label)
        cb = ttk.Combobox(top, textvariable=var_stu, width=30, state="readonly",
                          values=labels)
        cb.pack(side="left", padx=4)
        lbl_hint = ttk.Label(win, text="", style="Muted.TLabel",
                             wraplength=430, justify="left")
        lbl_hint.pack(anchor="w", padx=10, pady=(0, 4))

        def _update_hint(event=None):
            sid_now = sid_by_label.get(var_stu.get(), "")
            if sid_now in self.online:
                lbl_hint.config(text="该学生在线：消息会立即弹窗显示在其学生端。")
            else:
                lbl_hint.config(
                    text="该学生当前离线：消息会保存到离线留言，学生下次上线登录时自动弹窗送达。")

        cb.bind("<<ComboboxSelected>>", _update_hint)
        _update_hint()

        txt = tk.Text(win, height=7)
        txt.pack(fill="both", expand=True, padx=10)
        txt.focus_set()

        def send():
            sid_now = sid_by_label.get(var_stu.get(), "")
            if not sid_now:
                messagebox.showwarning("提示", "请选择接收学生", parent=win)
                return
            text = txt.get("1.0", "end").strip()
            if not text:
                messagebox.showwarning("提示", "请输入消息内容", parent=win)
                return
            res = self._request({"type": "private_msg", "student_id": sid_now,
                                 "text": text})
            if res and res.get("ok"):
                win.destroy()
                self.lbl_tip.config(text=res.get("msg", "消息已发送"))
            else:
                messagebox.showerror(
                    "失败", res.get("msg", "发送失败") if res else "无响应",
                    parent=win)

        bar = ttk.Frame(win)
        bar.pack(fill="x", padx=10, pady=10)
        ttk.Button(bar, text="发送", style="Accent.TButton",
                   command=send).pack(side="left")
        ttk.Button(bar, text="取消", command=win.destroy).pack(side="right")

    # ---------- 操作日志查看 ----------
    def open_log_viewer(self):
        win = tk.Toplevel(self.root)
        win.title("操作日志")
        win.geometry("920x620")
        bar = ttk.Frame(win)
        bar.pack(fill="x", padx=10, pady=8)
        ttk.Label(bar, text="日期：").pack(side="left")
        days = applog.list_log_days()
        var_day = tk.StringVar(value=days[0] if days else "")
        cb_day = ttk.Combobox(bar, textvariable=var_day, width=12,
                              state="readonly", values=days)
        cb_day.pack(side="left", padx=4)
        ttk.Label(bar, text="级别：").pack(side="left", padx=(8, 0))
        var_lv = tk.StringVar(value="全部")
        ttk.Combobox(bar, textvariable=var_lv, width=10, state="readonly",
                     values=["全部", "警告及错误", "仅错误"]
                     ).pack(side="left", padx=4)
        ttk.Label(bar, text="关键词：").pack(side="left", padx=(8, 0))
        var_kw = tk.StringVar()
        ent_kw = ttk.Entry(bar, textvariable=var_kw, width=16)
        ent_kw.pack(side="left", padx=4)

        frame = ttk.Frame(win)
        frame.pack(fill="both", expand=True, padx=10, pady=(0, 4))
        txt = tk.Text(frame, wrap="none", font=("Consolas", 10))
        ysb = ttk.Scrollbar(frame, orient="vertical", command=txt.yview)
        txt.configure(yscrollcommand=ysb.set)
        ysb.pack(side="right", fill="y")
        txt.pack(side="left", fill="both", expand=True)
        lbl_info = ttk.Label(win, text="", foreground="gray")
        lbl_info.pack(anchor="w", padx=12, pady=(0, 8))

        def load_log():
            lines = applog.read_log(var_day.get().strip() or None)
            lv = var_lv.get()
            kw = var_kw.get().strip().lower()
            out = []
            for ln in lines:
                if lv == "警告及错误" and ("[WARN]" not in ln
                                           and "[ERROR]" not in ln):
                    continue
                if lv == "仅错误" and "[ERROR]" not in ln:
                    continue
                if kw and kw not in ln.lower():
                    continue
                out.append(ln)
            txt.config(state="normal")
            txt.delete("1.0", "end")
            txt.insert("1.0", "\n".join(out) if out else "（没有符合条件的日志）")
            txt.see("end")
            txt.config(state="disabled")
            lbl_info.config(text="共 %d 条记录 · 日志目录：%s"
                                 % (len(out), config.LOG_DIR))

        def refresh():
            ds = applog.list_log_days()
            cb_day.config(values=ds)
            if var_day.get() not in ds:
                var_day.set(ds[0] if ds else "")
            load_log()

        def open_dir():
            try:
                os.makedirs(config.LOG_DIR, exist_ok=True)
                os.startfile(config.LOG_DIR)
            except Exception as e:
                messagebox.showerror("失败", "无法打开日志目录：%s" % e, parent=win)

        ttk.Button(bar, text="刷新", command=refresh).pack(side="left", padx=(6, 0))
        cb_day.bind("<<ComboboxSelected>>", lambda e: load_log())
        ent_kw.bind("<Return>", lambda e: load_log())
        bar2 = ttk.Frame(win)
        bar2.pack(fill="x", padx=10, pady=(0, 8))
        ttk.Button(bar2, text="查询", style="Accent.TButton",
                   command=load_log).pack(side="left")
        ttk.Button(bar2, text="打开日志目录", command=open_dir
                   ).pack(side="left", padx=6)
        ttk.Button(bar2, text="关闭", command=win.destroy).pack(side="right")
        refresh()

    def _on_watch_closed(self, sid):
        self.watch_windows.pop(sid, None)
        if self.connected and self.sock:
            try:
                # 只退订高清流；若屏幕墙还开着，学生会自动回落到缩略图流
                proto.send_msg(self.sock, {"type": "screen_stop",
                                           "student_id": sid, "mode": "full"})
            except Exception:
                pass

    def kick_selected(self):
        if not self.connected:
            return
        sid = self._selected_sid()
        if not sid:
            return
        if not messagebox.askyesno("确认", "确定断开学生 %s？" % sid):
            return
        res = self._request({"type": "kick", "student_id": sid})
        if res and res.get("ok"):
            messagebox.showinfo("成功", res.get("msg", "已断开"))
        else:
            messagebox.showerror("失败", res.get("msg", "失败") if res else "无响应")

    def add_student(self):
        if not self.connected:
            messagebox.showwarning("提示", "请先启动并连接服务器")
            return
        sid = self.var_new_sid.get().strip()
        name = self.var_new_name.get().strip()
        if not sid or not name:
            messagebox.showwarning("提示", "请填写学号和姓名")
            return
        res = self._request({"type": "save_student",
                             "student_id": sid, "name": name,
                             "password": self.var_new_pwd.get().strip()})
        if res and res.get("ok"):
            self.var_new_sid.set("")
            self.var_new_name.set("")
            self.var_new_pwd.set("")
            self.lbl_tip.config(text=res.get("msg", "已保存"))
            try:
                self.tv_students.selection_set(sid)
                self.tv_students.see(sid)
            except Exception:
                pass
        else:
            messagebox.showerror("失败", res.get("msg", "保存失败") if res else "无响应")

    def delete_student(self):
        if not self.connected:
            return
        sel = self.tv_students.selection()
        if not sel:
            messagebox.showinfo("提示", "请先在下方列表中选择要删除的学生")
            return
        sid = sel[0]
        name = self.students.get(sid, {}).get("name", sid)
        if not messagebox.askyesno("确认", "确定删除学生 %s（%s）？\n删除后该学生将无法登录。"
                                   % (name, sid)):
            return
        res = self._request({"type": "delete_student", "student_id": sid})
        if res and res.get("ok"):
            self.lbl_tip.config(text=res.get("msg", "已删除"))
        else:
            messagebox.showerror("失败", res.get("msg", "删除失败") if res else "无响应")

    def reset_student_password(self):
        if not self.connected:
            messagebox.showwarning("提示", "请先启动并连接服务器")
            return
        sel = self.tv_students.selection()
        if not sel:
            messagebox.showinfo("提示", "请先在下方列表中选择学生")
            return
        sid = sel[0]
        info = self.students.get(sid, {})
        name = info.get("name", sid)
        pwd = config.DEFAULT_STUDENT_PASSWORD
        if not messagebox.askyesno(
                "确认重置", "将学生 %s（%s）的密码重置为 %s？"
                % (name, sid, pwd)):
            return
        res = self._request({"type": "save_student", "student_id": sid,
                             "name": name, "password": pwd})
        if res and res.get("ok"):
            self.lbl_tip.config(text="已重置 %s 的密码为 %s" % (name, pwd))
        else:
            messagebox.showerror("失败",
                                 res.get("msg", "重置失败") if res else "无响应")

    # ---------- 考勤统计报表 ----------
    def open_attendance_report(self):
        if not self.connected:
            messagebox.showwarning("提示", "请先启动并连接服务器")
            return
        win = tk.Toplevel(self.root)
        win.title("考勤统计报表")
        win.geometry("880x560")

        bar = ttk.Frame(win)
        bar.pack(fill="x", padx=10, pady=8)
        ttk.Label(bar, text="起止日期：").pack(side="left")
        today = datetime.now()
        var_start = tk.StringVar(value=today.strftime("%Y-%m-01"))
        var_end = tk.StringVar(value=today.strftime("%Y-%m-%d"))
        ttk.Entry(bar, textvariable=var_start, width=12).pack(side="left", padx=2)
        ttk.Label(bar, text="至").pack(side="left")
        ttk.Entry(bar, textvariable=var_end, width=12).pack(side="left", padx=2)

        cols = ("sid", "name", "attend", "late", "early", "leave",
                "absent", "rate", "face")
        tv = ttk.Treeview(win, columns=cols, show="headings")
        for c, t, w in [("sid", "学号", 120), ("name", "姓名", 100),
                        ("attend", "出勤天数", 90), ("late", "迟到", 60),
                        ("early", "早退", 60), ("leave", "请假", 60),
                        ("absent", "缺勤", 60), ("rate", "出勤率", 90),
                        ("face", "刷脸签到", 90)]:
            tv.heading(c, text=t)
            tv.column(c, width=w, anchor="center")
        tv.pack(fill="both", expand=True, padx=10, pady=6)

        lbl_info = ttk.Label(win, text="选择日期区间后点「开始统计」（应到天数按周一至周五计算）",
                             foreground="gray")
        lbl_info.pack(anchor="w", padx=10)

        rows_ref = {"rows": []}

        def do_stat():
            for i in tv.get_children():
                tv.delete(i)
            res = self._request({"type": "attendance_report",
                                 "start": var_start.get().strip(),
                                 "end": var_end.get().strip()})
            if not res or not res.get("ok"):
                messagebox.showerror("失败",
                                     (res or {}).get("msg", "统计失败"),
                                     parent=win)
                return
            rows_ref["rows"] = res.get("rows") or []
            for r in rows_ref["rows"]:
                tv.insert("", "end", values=(
                    r.get("student_id", ""), r.get("name", ""),
                    r.get("attend", 0), r.get("late", 0),
                    r.get("early", 0), r.get("leave", 0),
                    r.get("absent", 0), "%.1f%%" % r.get("rate", 0),
                    r.get("face", 0)))
            lbl_info.config(
                text="统计区间：%s 至 %s，应到工作日 %d 天，共 %d 名学生"
                % (res.get("start"), res.get("end"),
                   res.get("weekdays", 0), len(rows_ref["rows"])))

        def export():
            rows = rows_ref["rows"]
            if not rows:
                messagebox.showinfo("提示", "请先点「开始统计」", parent=win)
                return
            headers = ["学号", "姓名", "出勤天数", "迟到次数",
                       "早退次数", "请假天数", "缺勤天数",
                       "出勤率(%)", "刷脸签到次数"]
            data = [[r.get("student_id", ""), r.get("name", ""),
                     r.get("attend", 0), r.get("late", 0),
                     r.get("early", 0), r.get("leave", 0),
                     r.get("absent", 0), r.get("rate", 0),
                     r.get("face", 0)] for r in rows]
            self._save_table_dialog(
                win, "考勤统计_%s_%s" % (var_start.get(), var_end.get()),
                headers, data, sheet_title="考勤统计")

        b = ttk.Frame(win)
        b.pack(fill="x", padx=10, pady=8)
        ttk.Button(b, text="开始统计", command=do_stat).pack(side="left")
        ttk.Button(b, text="导出表格", command=export).pack(side="left", padx=8)
        ttk.Button(b, text="关闭", command=win.destroy).pack(side="right")
        do_stat()

    # ---------- 学生月度签到图表 ----------
    def open_monthly_chart(self):
        if not self.connected:
            messagebox.showwarning("提示", "请先启动并连接服务器")
            return
        if not self.students:
            messagebox.showinfo("提示", "暂无学生档案，请先在「学生档案」中添加学生")
            return
        win = tk.Toplevel(self.root)
        win.title("学生月度签到图表")
        win.geometry("980x760")

        bar = ttk.Frame(win)
        bar.pack(fill="x", padx=12, pady=8)
        ttk.Label(bar, text="选择学生：").pack(side="left")
        items = sorted(self.students.items(),
                       key=lambda kv: str(kv[0]))
        labels = ["%s  %s" % (sid, info.get("name", ""))
                  for sid, info in items]
        sid_by_label = {lab: sid for lab, (sid, _i) in zip(labels, items)}
        var_stu = tk.StringVar()
        cb_stu = ttk.Combobox(bar, textvariable=var_stu, width=26,
                              values=labels, state="readonly")
        cb_stu.pack(side="left", padx=4)

        ttk.Label(bar, text="年份：").pack(side="left", padx=(12, 0))
        years = {str(datetime.now().year)}
        for r in self.checkins:
            t = str(r.get("time", ""))
            if len(t) >= 4 and t[:4].isdigit():
                years.add(t[:4])
        years = sorted(years, reverse=True)
        var_year = tk.StringVar(value=years[0])
        cb_year = ttk.Combobox(bar, textvariable=var_year, width=8,
                               values=years, state="readonly")
        cb_year.pack(side="left", padx=4)
        ttk.Button(bar, text="刷新图表", style="Accent.TButton",
                   command=lambda: load()).pack(side="left", padx=6)
        ttk.Button(bar, text="历史明细",
                   command=lambda: self.open_student_history(
                       sid_by_label.get(var_stu.get()),
                       var_year.get())).pack(side="left", padx=4)
        ttk.Button(bar, text="关闭", command=win.destroy).pack(side="right")

        lbl_sum = ttk.Label(win, text="请选择学生查看月度签到情况",
                            style="PageTitle.TLabel")
        lbl_sum.pack(anchor="w", padx=14, pady=(0, 4))
        lbl_tip = ttk.Label(win, text="", style="Muted.TLabel")
        lbl_tip.pack(anchor="w", padx=14, pady=(0, 4))

        canvas = tk.Canvas(win, height=330, bg="#FFFFFF",
                           highlightthickness=1, highlightbackground="#DCE3EC")
        canvas.pack(fill="x", padx=12, pady=4)

        cols = ("month", "attend", "late", "early", "leave",
                "absent", "rate", "face")
        tv = ttk.Treeview(win, columns=cols, show="headings", height=10)
        for c, t, w in [("month", "月份", 80), ("attend", "出勤天数", 95),
                        ("late", "迟到", 65), ("early", "早退", 65),
                        ("leave", "请假", 70), ("absent", "缺勤", 70),
                        ("rate", "出勤率", 90), ("face", "刷脸签到", 95)]:
            tv.heading(c, text=t)
            tv.column(c, width=w, anchor="center")
        tv.pack(fill="both", expand=True, padx=12, pady=6)

        state = {"rows": [], "title": ""}

        def draw_chart():
            canvas.delete("all")
            w = canvas.winfo_width()
            h = canvas.winfo_height()
            if w < 100 or h < 80:
                w, h = 940, 320
            rows = state["rows"]
            left, right, top_m, bot_m = 50, 22, 44, 34
            plot_w = w - left - right
            plot_h = h - top_m - bot_m
            if plot_w <= 10 or plot_h <= 10:
                return
            # 图例
            legend = [("出勤", ui_theme.PRIMARY), ("请假", "#F59E0B"),
                      ("缺勤", "#F87171")]
            lx = left
            for text, color in legend:
                canvas.create_rectangle(lx, 14, lx + 14, 28,
                                        fill=color, outline=color)
                canvas.create_text(lx + 20, 21, text=text, anchor="w",
                                   fill=ui_theme.TEXT,
                                   font=(ui_theme.FONT_FAMILY, 10))
                lx += 82
            canvas.create_text(w - right, 21, text=state["title"], anchor="e",
                               fill=ui_theme.MUTED,
                               font=(ui_theme.FONT_FAMILY, 10))
            if not rows or all(r["attend"] == 0 and r["leave"] == 0 and
                               r["absent"] == 0 for r in rows):
                canvas.create_text(w / 2, h / 2,
                                   text="该年度暂无签到记录",
                                   fill=ui_theme.MUTED,
                                   font=(ui_theme.FONT_FAMILY, 13))
                return
            peak = max([max(r["attend"], r["leave"], r["absent"])
                        for r in rows] + [1])
            step = max(1, int(math.ceil(peak / 4.0)))
            top_val = step * 4
            # 网格线与纵轴刻度
            for i in range(5):
                val = step * i
                y = top_m + plot_h - int(plot_h * (val / float(top_val)))
                canvas.create_line(left, y, left + plot_w, y,
                                   fill="#E5E7EB")
                canvas.create_text(left - 8, y, text=str(val), anchor="e",
                                   fill=ui_theme.MUTED,
                                   font=(ui_theme.FONT_FAMILY, 9))
            # 柱子
            group_w = plot_w / 12.0
            bar_w = max(4, min(14, int((group_w - 14) / 3)))
            bars = [("attend", ui_theme.PRIMARY),
                    ("leave", "#F59E0B"), ("absent", "#F87171")]
            for idx, r in enumerate(rows):
                gx = left + group_w * idx + group_w / 2.0
                total_w = bar_w * 3 + 4
                x0 = gx - total_w / 2.0
                for bi, (key, color) in enumerate(bars):
                    val = r[key]
                    bh = int(plot_h * (val / float(top_val)))
                    bx = x0 + bi * (bar_w + 2)
                    by = top_m + plot_h
                    if val > 0:
                        bh = max(2, bh)
                        canvas.create_rectangle(bx, by - bh, bx + bar_w, by,
                                                fill=color, outline=color)
                    if key == "attend" and val > 0:
                        canvas.create_text(gx, by - bh - 8, text=str(val),
                                           fill=ui_theme.PRIMARY,
                                           font=(ui_theme.FONT_FAMILY, 9,
                                                 "bold"))
                canvas.create_text(gx, top_m + plot_h + 14,
                                   text="%d月" % r["month"],
                                   fill=ui_theme.TEXT,
                                   font=(ui_theme.FONT_FAMILY, 9))
            # 横轴
            canvas.create_line(left, top_m + plot_h, left + plot_w,
                               top_m + plot_h, fill="#CBD5E1")

        def load():
            label = var_stu.get() or (labels[0] if labels else "")
            sid = sid_by_label.get(label)
            if not sid:
                return
            res = self._request({"type": "monthly_report",
                                 "student_id": sid,
                                 "year": var_year.get()})
            if not res or not res.get("ok"):
                messagebox.showerror(
                    "失败", (res or {}).get("msg", "获取月度数据失败"),
                    parent=win)
                return
            rows = res.get("rows") or []
            state["rows"] = rows
            state["title"] = "%s年 %s（%s）" % (
                res.get("year"), res.get("name", ""), res.get("student_id", ""))
            lbl_sum.config(text="%s 月度签到情况" % state["title"])
            lbl_tip.config(
                text="全年出勤 %d 天 · 迟到 %d 次 · 早退 %d 次 · 请假 %d 天 · "
                     "缺勤 %d 天 · 刷脸签到 %d 次" % (
                         res.get("total_attend", 0), res.get("total_late", 0),
                         res.get("total_early", 0), res.get("total_leave", 0),
                         res.get("total_absent", 0), res.get("total_face", 0)))
            for i in tv.get_children():
                tv.delete(i)
            for r in rows:
                tv.insert("", "end", values=(
                    "%d月" % r.get("month", 0), r.get("attend", 0),
                    r.get("late", 0), r.get("early", 0),
                    r.get("leave", 0), r.get("absent", 0),
                    "%.1f%%" % r.get("rate", 0), r.get("face", 0)))
            ui_theme.zebra(tv)
            draw_chart()

        def on_resize(event=None):
            draw_chart()

        canvas.bind("<Configure>", on_resize)
        cb_stu.bind("<<ComboboxSelected>>", lambda e: load())
        cb_year.bind("<<ComboboxSelected>>", lambda e: load())
        if labels:
            var_stu.set(labels[0])
        win.after(50, load)

    # ---------- 学生历史签到记录 ----------
    def open_student_history(self, student_id=None, year=None):
        if not self.connected:
            messagebox.showwarning("提示", "请先启动并连接服务器")
            return
        if not self.students:
            messagebox.showinfo("提示", "暂无学生档案，请先在「学生档案」中添加学生")
            return
        win = tk.Toplevel(self.root)
        win.title("学生历史签到记录")
        win.geometry("860x660")

        bar = ttk.Frame(win)
        bar.pack(fill="x", padx=12, pady=8)
        ttk.Label(bar, text="学生：").pack(side="left")
        items = sorted(self.students.items(), key=lambda kv: str(kv[0]))
        labels = ["%s  %s" % (sid, info.get("name", ""))
                  for sid, info in items]
        sid_by_label = {lab: sid for lab, (sid, _i) in zip(labels, items)}
        var_stu = tk.StringVar()
        cb_stu = ttk.Combobox(bar, textvariable=var_stu, width=24,
                              values=labels, state="readonly")
        cb_stu.pack(side="left", padx=4)
        picked = False
        if student_id:
            sid_s = str(student_id)
            for lab, sid in sid_by_label.items():
                if sid == sid_s:
                    var_stu.set(lab)
                    picked = True
                    break
        if not picked and labels:
            var_stu.set(labels[0])

        ttk.Label(bar, text="年份：").pack(side="left", padx=(10, 0))
        years = {str(datetime.now().year)}
        for r in self.checkins:
            t = str(r.get("time", ""))
            if len(t) >= 4 and t[:4].isdigit():
                years.add(t[:4])
        year_vals = ["全部"] + sorted(years, reverse=True)
        init_year = str(year) if year and str(year) in years else "全部"
        var_year = tk.StringVar(value=init_year)
        cb_year = ttk.Combobox(bar, textvariable=var_year, width=8,
                               values=year_vals, state="readonly")
        cb_year.pack(side="left", padx=4)

        ttk.Label(bar, text="月份：").pack(side="left", padx=(10, 0))
        month_vals = ["全部"] + ["%d月" % m for m in range(1, 13)]
        var_month = tk.StringVar(value="全部")
        cb_month = ttk.Combobox(bar, textvariable=var_month, width=7,
                                values=month_vals, state="readonly")
        cb_month.pack(side="left", padx=4)
        ttk.Button(bar, text="关闭", command=win.destroy).pack(side="right")
        ttk.Button(bar, text="删除所选", style="Danger.TButton",
                   command=lambda: del_selected()).pack(side="right", padx=6)

        lbl_sum = ttk.Label(win, text="", style="PageTitle.TLabel")
        lbl_sum.pack(anchor="w", padx=14, pady=(0, 4))

        frame = ttk.Frame(win)
        frame.pack(fill="both", expand=True, padx=12, pady=6)
        cols = ("date", "time", "type", "late", "early", "face")
        tv = ttk.Treeview(frame, columns=cols, show="headings",
                          selectmode="extended")
        rec_map = {}
        for c, t, w in [("date", "日期", 130), ("time", "时间", 110),
                        ("type", "类型", 90), ("late", "迟到", 80),
                        ("early", "早退", 80), ("face", "刷脸核验", 100)]:
            tv.heading(c, text=t)
            tv.column(c, width=w, anchor="center")
        vsb = ttk.Scrollbar(frame, orient="vertical", command=tv.yview)
        tv.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y")
        tv.pack(side="left", fill="both", expand=True)

        def load():
            sid = sid_by_label.get(var_stu.get(), "")
            info = self.students.get(sid, {})
            y = var_year.get()
            mv = var_month.get()
            m = None
            if mv.endswith("月") and mv[:-1].isdigit():
                m = int(mv[:-1])
            rows = [r for r in self.checkins
                    if str(r.get("student_id", "")) == sid]
            if y != "全部":
                rows = [r for r in rows
                        if str(r.get("time", "")).startswith(y)]
            if m is not None:
                rows = [r for r in rows
                        if str(r.get("time", ""))[5:7] == "%02d" % m]
            rows.sort(key=lambda r: r.get("time", ""), reverse=True)
            for i in tv.get_children():
                tv.delete(i)
            rec_map.clear()
            in_n = out_n = late = early = face = 0
            for idx, r in enumerate(rows):
                t = str(r.get("time", ""))
                typ = "签到" if r.get("type") == "in" else "签退"
                if r.get("type") == "in":
                    in_n += 1
                else:
                    out_n += 1
                if r.get("late"):
                    late += 1
                if r.get("early"):
                    early += 1
                if r.get("face_verified"):
                    face += 1
                iid = "h%d" % idx
                rec_map[iid] = r
                tv.insert("", "end", iid=iid, values=(
                    t[:10], t[11:19], typ,
                    "是" if r.get("late") else "",
                    "是" if r.get("early") else "",
                    "是" if r.get("face_verified") else ""))
            ui_theme.zebra(tv)
            scope = (y if y != "全部" else "全部年份")
            if mv != "全部":
                scope += " " + mv
            lbl_sum.config(
                text="%s（%s） %s 共 %d 条：签到 %d · 签退 %d · 迟到 %d · "
                     "早退 %d · 刷脸 %d" % (
                         info.get("name", ""), sid, scope, len(rows),
                         in_n, out_n, late, early, face))

        def del_selected():
            sel = tv.selection()
            if not sel:
                messagebox.showinfo(
                    "提示", "请先在列表中选择要删除的签到记录（按住 Ctrl 可多选）",
                    parent=win)
                return
            recs = [rec_map[i] for i in sel if i in rec_map]
            if not recs:
                return
            if not messagebox.askyesno(
                    "确认删除", "确定删除选中的 %d 条签到记录？删除后不可恢复。"
                    % len(recs), parent=win):
                return
            res = self._request({"type": "checkin_delete", "records": [
                {"student_id": r.get("student_id", ""),
                 "time": r.get("time", ""), "type": r.get("type", "")}
                for r in recs]})
            if res and res.get("ok"):
                self.lbl_tip.config(text=res.get("msg", "已删除"))
                try:
                    load()
                except Exception:
                    pass
            else:
                messagebox.showerror(
                    "失败", res.get("msg", "删除失败") if res else "无响应",
                    parent=win)

        for cb in (cb_stu, cb_year, cb_month):
            cb.bind("<<ComboboxSelected>>", lambda e: load())
        # 窗口打开期间数据刷新时自动重载；关闭后移除注册
        self._history_refresh[win] = load

        def _on_destroy(event, w=win):
            if event.widget is w:
                self._history_refresh.pop(w, None)

        win.bind("<Destroy>", _on_destroy)
        load()

    # ---------- 教师修改密码 ----------
    def change_teacher_password(self):
        if not self.connected:
            messagebox.showwarning("提示", "请先连接服务器")
            return
        win = tk.Toplevel(self.root)
        win.title("修改教师密码")
        win.geometry("460x330")
        win.transient(self.root)

        frm = ttk.Frame(win)
        frm.pack(fill="x", padx=20, pady=14)
        ttk.Label(frm, text="账号：").grid(row=0, column=0, sticky="e", pady=6)
        ttk.Label(frm, text=self.username or "").grid(row=0, column=1, sticky="w")
        ttk.Label(frm, text="原密码：").grid(row=1, column=0, sticky="e", pady=6)
        var_old = tk.StringVar()
        ttk.Entry(frm, textvariable=var_old, show="*", width=22).grid(
            row=1, column=1, pady=6)
        ttk.Label(frm, text="新密码：").grid(row=2, column=0, sticky="e", pady=6)
        var_new = tk.StringVar()
        ttk.Entry(frm, textvariable=var_new, show="*", width=22).grid(
            row=2, column=1, pady=6)
        ttk.Label(frm, text="确认新密码：").grid(row=3, column=0, sticky="e", pady=6)
        var_new2 = tk.StringVar()
        ttk.Entry(frm, textvariable=var_new2, show="*", width=22).grid(
            row=3, column=1, pady=6)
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
            res = self._request({"type": "change_teacher_password",
                                 "old_password": var_old.get(),
                                 "new_password": new})
            if res and res.get("ok"):
                # 同步保存，断线重连时使用新密码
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

    def undo_roster(self):
        if not self.connected:
            messagebox.showwarning("提示", "请先启动并连接服务器")
            return
        if not self.roster_history:
            messagebox.showinfo("提示", "没有可撤销的档案修改")
            return
        last = self.roster_history[-1]
        if not messagebox.askyesno(
                "确认撤销",
                "将撤销上一次档案修改，恢复到修改前的名单：\n\n%s\n（%s）" % (
                    last.get("action", ""), last.get("time", ""))):
            return
        res = self._request({"type": "undo_roster"})
        if res and res.get("ok"):
            self.lbl_tip.config(text=res.get("msg", "已撤销"))
        else:
            messagebox.showerror("失败", res.get("msg", "撤销失败") if res else "无响应")

    def _on_student_select(self, event=None):
        sel = self.tv_students.selection()
        if not sel:
            return
        sid = sel[0]
        self.var_new_sid.set(sid)
        info = self.students.get(sid, {})
        self.var_new_name.set(info.get("name", ""))
        # 密码以哈希存储，无法回填明文；留空即代表不修改
        self.var_new_pwd.set("")
        self.lbl_roster_last.config(
            text="已选中 %s；密码留空=不改，填写新密码=重置" % sid)

    # ---------- 批量导入 ----------
    def batch_import(self):
        if not self.connected:
            messagebox.showwarning("提示", "请先启动并连接服务器")
            return
        win = tk.Toplevel(self.root)
        win.title("批量导入学生")
        win.geometry("520x460")
        ttk.Label(win, text="每行一条：学号 姓名 密码（空格、Tab 或逗号分隔；密码可省略，默认 123456）",
                  foreground="gray").pack(anchor="w", padx=10, pady=(10, 4))
        txt = tk.Text(win, height=12)
        txt.pack(fill="both", expand=True, padx=10)
        txt.insert("1.0", "2024001 张小明 123456\n2024002 李小红")
        info = ttk.Label(win, text="", foreground="gray")
        info.pack(anchor="w", padx=10)

        def import_text():
            items = self._parse_roster_text(txt.get("1.0", "end"))
            if not items:
                messagebox.showwarning("提示", "没有解析到有效数据（每行需：学号 姓名 [密码]）",
                                       parent=win)
                return
            res = self._request({"type": "save_students", "students": items})
            if res and res.get("ok"):
                win.destroy()
                self.lbl_tip.config(text=res.get("msg", "导入完成"))
            else:
                messagebox.showerror("失败",
                                     res.get("msg", "导入失败") if res else "无响应",
                                     parent=win)

        bar = ttk.Frame(win)
        bar.pack(fill="x", padx=10, pady=10)
        ttk.Button(bar, text="从文本导入", command=import_text).pack(side="left")
        ttk.Button(bar, text="从文件导入（CSV/Excel）",
                   command=lambda: self._import_roster_file(win)).pack(side="left", padx=6)
        ttk.Button(bar, text="取消", command=win.destroy).pack(side="right")

    @staticmethod
    def _parse_roster_text(text):
        items = []
        seen = set()
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            parts = [p for p in re.split(r"[\s,，;；\t]+", line) if p]
            if len(parts) < 2:
                continue
            sid, name = parts[0], parts[1]
            if sid.lower() in ("学号", "id", "sid"):
                continue  # 跳过表头
            if sid in seen:
                continue
            seen.add(sid)
            item = {"student_id": sid, "name": name}
            if len(parts) >= 3:
                item["password"] = parts[2]
            items.append(item)
        return items

    def _import_roster_file(self, parent):
        path = filedialog.askopenfilename(
            parent=parent, title="选择学生名单文件",
            filetypes=[("表格文件", "*.csv *.xlsx *.xls"), ("所有文件", "*.*")])
        if not path:
            return
        items = []
        ext = os.path.splitext(path)[1].lower()
        try:
            if ext in (".xlsx", ".xls"):
                try:
                    import openpyxl
                except ImportError:
                    messagebox.showerror(
                        "缺少依赖",
                        "读取 Excel 需要 openpyxl 库。\n请用 Excel 另存为 CSV 后再导入。",
                        parent=parent)
                    return
                wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
                ws = wb.active
                lines = []
                for row in ws.iter_rows(values_only=True):
                    if row and row[0] is not None:
                        cells = [str(c) for c in row[:3] if c is not None]
                        lines.append(" ".join(cells))
                wb.close()
                items = self._parse_roster_text("\n".join(lines))
            else:
                raw = None
                for enc in ("utf-8-sig", "gbk", "utf-8"):
                    try:
                        with open(path, "r", encoding=enc) as f:
                            raw = f.read()
                        break
                    except UnicodeDecodeError:
                        continue
                if raw is None:
                    raise ValueError("无法识别文件编码")
                items = self._parse_roster_text(raw)
        except Exception as e:
            messagebox.showerror("读取失败", str(e), parent=parent)
            return
        if not items:
            messagebox.showwarning("提示", "文件中没有解析到有效数据（前两列应为学号、姓名）",
                                   parent=parent)
            return
        res = self._request({"type": "save_students", "students": items})
        if res and res.get("ok"):
            parent.destroy()
            self.lbl_tip.config(text=res.get("msg", "导入完成"))
        else:
            messagebox.showerror("失败", res.get("msg", "导入失败") if res else "无响应",
                                 parent=parent)

    # ---------- 项目点评 ----------
    def _selected_roster_sid(self):
        sel = self.tv_students.selection()
        if not sel:
            messagebox.showinfo("提示", "请先在学生档案列表中选择一名学生")
            return None
        return sel[0]

    def enroll_face_selected(self):
        if not self.connected:
            messagebox.showwarning("提示", "请先启动并连接服务器")
            return
        if not face_engine.available():
            messagebox.showerror("无法使用", "未安装 OpenCV，无法使用人脸功能")
            return
        sid = self._selected_roster_sid()
        if not sid:
            return
        name = self.students.get(sid, {}).get("name", "")

        def done(frames):
            if not frames:
                return
            res = self._request({"type": "face_enroll", "student_id": sid,
                                 "frames": frames}, timeout=20)
            if res and res.get("ok"):
                self.lbl_tip.config(text="已采集人脸：%s（%s）" % (name, sid))
                messagebox.showinfo("完成", res.get("msg", "采集成功"))
            else:
                messagebox.showerror("失败",
                                     res.get("msg", "采集失败") if res else "无响应")

        face_ui.show_capture(
            self.root, "采集人脸 - %s（%s）" % (name, sid), "enroll", done,
            hint="请让该学生正对摄像头，按提示采集 %d 张" % config.FACE_SAMPLES)

    def enroll_my_face(self):
        """录入当前教师账号的人脸，之后可在登录窗口刷脸进入教师端"""
        if not self.connected:
            messagebox.showwarning("提示", "请先启动并连接服务器")
            return
        if not face_engine.available():
            messagebox.showerror("无法使用", "未安装 OpenCV，无法使用人脸功能")
            return
        face_id = face_engine.teacher_face_id(self.username)

        def done(frames):
            if not frames:
                return
            res = self._request({"type": "face_enroll", "student_id": face_id,
                                 "frames": frames}, timeout=20)
            if res and res.get("ok"):
                self.lbl_tip.config(text="教师人脸已录入：%s" % self.username)
                messagebox.showinfo(
                    "完成", "%s\n下次启动程序时，选择「教师」后点「刷脸登录」即可直接进入"
                    % res.get("msg", "采集成功"))
            else:
                messagebox.showerror("失败",
                                     res.get("msg", "采集失败") if res else "无响应")

        face_ui.show_capture(
            self.root, "教师人脸录入 - %s" % self.username, "enroll", done,
            hint="请教师本人正对摄像头，按提示采集 %d 张；重新录入会覆盖旧样本"
                 % config.FACE_SAMPLES)

    def delete_face_selected(self):
        if not self.connected:
            messagebox.showwarning("提示", "请先启动并连接服务器")
            return
        sid = self._selected_roster_sid()
        if not sid:
            return
        if sid not in self.faces:
            messagebox.showinfo("提示", "该学生尚未录入人脸")
            return
        if not messagebox.askyesno("确认", "确定删除 %s（%s）的人脸样本？" % (
                self.students.get(sid, {}).get("name", ""), sid)):
            return
        res = self._request({"type": "face_delete", "student_id": sid})
        if res and res.get("ok"):
            self.lbl_tip.config(text=res.get("msg", "已删除"))
        else:
            messagebox.showerror("失败", res.get("msg", "删除失败") if res else "无响应")

    def face_level_dialog(self):
        if not self.connected:
            messagebox.showwarning("提示", "请先启动并连接服务器")
            return
        cur = self.settings.get("face_level", "normal")
        win = tk.Toplevel(self.root)
        win.title("人脸识别灵敏度")
        win.geometry("420x300")
        ttk.Label(win, text="选择刷脸识别灵敏度（影响登录与签到核验）：",
                  font=("微软雅黑", 10, "bold")).pack(anchor="w", padx=16, pady=(16, 8))
        var = tk.StringVar(value=cur)
        options = [
            ("strict", "严格：更安全，光线/角度不好时可能需要多试几次"),
            ("normal", "标准（推荐）：日常教室环境"),
            ("loose", "宽松：光线较暗或摄像头质量一般时更容易识别"),
        ]
        for val, text in options:
            ttk.Radiobutton(win, text=text, value=val, variable=var
                            ).pack(anchor="w", padx=24, pady=4)

        def save():
            res = self._request({"type": "save_face_settings",
                                 "level": var.get()})
            if res and res.get("ok"):
                win.destroy()
                self.lbl_tip.config(text=res.get("msg", "已保存"))
            else:
                messagebox.showerror("失败",
                                     res.get("msg", "保存失败") if res else "无响应",
                                     parent=win)

        bar = ttk.Frame(win)
        bar.pack(fill="x", padx=16, pady=14)
        ttk.Button(bar, text="保存", command=save).pack(side="left")
        ttk.Button(bar, text="取消", command=win.destroy).pack(side="right")

    def review_selected(self):
        if not self.connected:
            messagebox.showwarning("提示", "请先连接服务器")
            return
        sel = self.tv_projects.selection()
        if not sel:
            messagebox.showinfo("提示", "请先在列表中选中一条项目上报")
            return
        p = self._proj_map.get(sel[0])
        if not p:
            return
        win = tk.Toplevel(self.root)
        win.title("项目点评 - %s" % p.get("title", ""))
        win.geometry("520x460")
        ttk.Label(win, text="%s（%s %s）  上报于 %s" % (
            p.get("title", ""), p.get("student_id", ""), p.get("name", ""),
            p.get("time", "")), font=("微软雅黑", 10, "bold")).pack(anchor="w", padx=12, pady=8)
        # 科创项目与实名人脸联动：显示上报学生的人脸照片
        avatar = ttk.Label(win, text="人脸：未录入", foreground="gray")
        avatar.pack(anchor="w", padx=12)
        try:
            fres = self._request({"type": "face_photo",
                                  "student_id": p.get("student_id")}, timeout=8)
            if fres and fres.get("ok") and Image is not None:
                img = Image.open(io.BytesIO(
                    base64.b64decode(fres.get("photo", ""))))
                img = img.resize((110, 110), Image.BILINEAR)
                photo = ImageTk.PhotoImage(img)
                avatar.config(image=photo, text="  人脸已录入")
                avatar.image = photo
        except Exception:
            pass
        ttk.Label(win, text="项目描述：").pack(anchor="w", padx=12)
        desc = tk.Text(win, height=5)
        desc.pack(fill="x", padx=12)
        desc.insert("1.0", p.get("desc", ""))
        desc.config(state="disabled")
        row = ttk.Frame(win)
        row.pack(fill="x", padx=12, pady=8)
        ttk.Label(row, text="评审状态：").pack(side="left")
        var_status = tk.StringVar(value=p.get("status") or "已评审")
        ttk.Combobox(row, textvariable=var_status, width=12, state="readonly",
                     values=["待评审", "已评审", "需帮助", "已完成"]
                     ).pack(side="left")
        ttk.Label(win, text="教师点评（学生端会实时收到）：").pack(anchor="w", padx=12)
        cmt = tk.Text(win, height=5)
        cmt.pack(fill="both", expand=True, padx=12)
        cmt.insert("1.0", p.get("review", ""))

        def save():
            res = self._request({"type": "review_project",
                                 "student_id": p.get("student_id"),
                                 "time": p.get("time"),
                                 "status": var_status.get(),
                                 "comment": cmt.get("1.0", "end").strip()})
            if res and res.get("ok"):
                win.destroy()
                self.lbl_tip.config(text=res.get("msg", "点评已保存"))
            else:
                messagebox.showerror("失败",
                                     res.get("msg", "保存失败") if res else "无响应",
                                     parent=win)

        bar = ttk.Frame(win)
        bar.pack(fill="x", padx=12, pady=10)
        ttk.Button(bar, text="保存点评", command=save).pack(side="left")
        ttk.Button(bar, text="取消", command=win.destroy).pack(side="right")

    def refresh_data(self):
        if not self.connected:
            return
        try:
            proto.send_msg(self.sock, {"type": "get_data"})
        except Exception:
            pass

    def _save_table_dialog(self, parent, default_name, headers, rows,
                           sheet_title="Sheet1"):
        """弹出保存对话框，按扩展名导出 Excel 或 CSV；返回保存路径或 None"""
        use_xlsx = excel_export.has_excel()
        ext = ".xlsx" if use_xlsx else ".csv"
        ftypes = ([("Excel 工作簿", "*.xlsx"), ("CSV 文件", "*.csv")]
                  if use_xlsx else [("CSV 文件", "*.csv")])
        path = filedialog.asksaveasfilename(
            parent=parent or self.root, defaultextension=ext,
            initialfile=default_name + ext, filetypes=ftypes)
        if not path:
            return None
        try:
            fmt = excel_export.export_auto(path, headers, rows,
                                           sheet_title=sheet_title)
            tip = ("已导出：\n%s" % path) if fmt == "xlsx" else (
                "已导出为 CSV（未安装 Excel 组件）：\n%s" % path)
            messagebox.showinfo("导出成功", tip, parent=parent or self.root)
            return path
        except Exception as e:
            messagebox.showerror("失败", "导出失败：%s" % e,
                                 parent=parent or self.root)
            return None

    def export_checkins(self):
        # 导出当前筛选后列表中显示的结果（未筛选时为全部记录）
        rows_data = [self._checkin_map[i] for i in
                     self.tv_checkins.get_children()
                     if i in self._checkin_map]
        if not rows_data:
            messagebox.showinfo("提示", "当前没有可导出的签到记录")
            return
        headers = ["时间", "学号", "姓名", "类型", "迟到", "早退", "刷脸"]
        rows = []
        for r in rows_data:
            rows.append([r.get("time", ""), r.get("student_id", ""),
                         r.get("name", ""),
                         "签到" if r.get("type") == "in" else "签退",
                         "是" if r.get("late") else "",
                         "是" if r.get("early") else "",
                         "是" if r.get("face_verified") else ""])
        self._save_table_dialog(
            None, "签到记录_%s" % datetime.now().strftime("%Y%m%d"),
            headers, rows, sheet_title="签到记录")

    def export_projects(self):
        if not self.projects:
            messagebox.showinfo("提示", "暂无项目记录")
            return
        headers = ["上报时间", "学号", "姓名", "项目名称", "进度",
                   "评审状态", "描述", "教师点评"]
        rows = []
        for p in sorted(self.projects, key=lambda x: x.get("time", "")):
            rows.append([p.get("time", ""), p.get("student_id", ""),
                         p.get("name", ""), p.get("title", ""),
                         p.get("progress", ""), p.get("status", ""),
                         p.get("desc", ""), p.get("review", "")])
        self._save_table_dialog(
            None, "科创项目_%s" % datetime.now().strftime("%Y%m%d"),
            headers, rows, sheet_title="科创项目")

    # ---------- 退出 ----------
    def _safe_close(self):
        if self.sock:
            try:
                self.sock.close()
            except Exception:
                pass
            self.sock = None

    def _save_ui_state(self):
        """保存窗口大小与当前页签，下次打开自动恢复"""
        try:
            geo = "%dx%d" % (self.root.winfo_width(),
                             self.root.winfo_height())
            uistate.set_value("teacher_geometry", geo)
            uistate.set_value("teacher_tab",
                              self.nb.index(self.nb.select()))
        except Exception:
            pass

    def on_close(self, force=False):
        self._save_ui_state()
        self.running = False
        for w in list(self.watch_windows.values()):
            try:
                w.win.destroy()
            except Exception:
                pass
        self.watch_windows.clear()
        self._safe_close()
        if self.local_server is not None and self.local_server.is_running():
            if force or messagebox.askyesno(
                    "确认", "签到服务器仍在运行，是否一并停止？"):
                try:
                    self.local_server.stop()
                except Exception:
                    pass
        self.root.destroy()


def run(username, password=None, face_token=None, local_server=None,
        server_addr=None):
    root = tk.Tk()
    try:
        root.iconbitmap(config.resource_path("app.ico"))
    except Exception:
        pass
    app = TeacherApp(root)
    app.set_credentials(username, password, face_token)
    if local_server is not None and local_server.is_running():
        # 接管登录入口自动启动的服务器，避免重复启动/端口冲突
        app.local_server = local_server
        app._refresh_server_status()
        app.var_conn.set("127.0.0.1:%d" % local_server.port)
        ips = proto.get_local_ips()
        app.lbl_ips.config(text="本机：%s" % (ips[0] if ips else "127.0.0.1"))
    if server_addr:
        app.var_conn.set(server_addr)
    if face_token:
        # 刷脸登录后自动连接服务器，直达可用界面
        root.after(200, app.connect_server)
    root.mainloop()


if __name__ == "__main__":
    # 直接运行时使用默认账号
    run("admin", config.TEACHER_ACCOUNTS.get("admin", ""))
