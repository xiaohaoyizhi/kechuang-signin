# -*- coding: utf-8 -*-
"""科创生签到系统 - 主入口（统一登录）
启动后显示登录界面，选择身份后：
  - 教师：校验账号密码（或刷脸识别已录入的教师人脸）→ 打开教师端
  - 学生：填写学号与密码（或直接刷脸）→ 打开学生端
"""
import os
import json
import socket
import threading
import tkinter as tk
from tkinter import ttk, messagebox

import config
import protocol as proto
import ui_theme
import backup
import teachers
import applog

# 说明：face_engine / face_ui / server / student_client / teacher_client
# 在用到时才导入（延迟加载 OpenCV 等重型依赖），保证登录窗口秒开。

CFG_FILE = os.path.join(config.DATA_DIR, "student_config.json")


def save_student_cfg(addr, sid):
    try:
        os.makedirs(config.DATA_DIR, exist_ok=True)
        with open(CFG_FILE, "w", encoding="utf-8") as f:
            json.dump({"addr": addr, "student_id": sid},
                      f, ensure_ascii=False, indent=2)
    except Exception:
        pass


class LoginWindow:
    def __init__(self):
        self.root = tk.Tk()
        # 教师刷脸时自动启动的内嵌服务器（进入教师端后交由其接管）
        self._auto_server = None
        self.root.title("科创生签到系统 v%s" % config.APP_VERSION)
        self.root.geometry("480x560")
        self.root.resizable(False, False)
        # 统一放大全局字体与按钮（含 Big.TButton 大按钮样式）
        ui_theme.apply(self.root)
        applog.install_tk(self.root)
        self.root.after(600, lambda: check_update(self.root))
        try:
            self.root.iconbitmap(config.resource_path("app.ico"))
        except Exception:
            pass

        # 白色卡片承载登录表单（细边框，居中）
        card_outer, card = ui_theme.card(self.root)
        card_outer.pack(fill="x", padx=24, pady=(18, 8))
        card.configure(padx=24, pady=20)

        ttk.Label(card, text="科创生签到系统", style="Title.TLabel").pack(
            pady=(2, 2))
        ttk.Label(card, text="请选择身份并登录", style="CardMuted.TLabel").pack(
            pady=(0, 14))

        # 身份选择
        role_frame = tk.Frame(card, bg=ui_theme.CARD)
        role_frame.pack(fill="x")
        self.var_role = tk.StringVar(value="student")
        ttk.Radiobutton(role_frame, text="学生登录", value="student",
                        variable=self.var_role, style="Card.TRadiobutton",
                        command=self._switch).pack(side="left", padx=(30, 18))
        ttk.Radiobutton(role_frame, text="教师登录", value="teacher",
                        variable=self.var_role, style="Card.TRadiobutton",
                        command=self._switch).pack(side="left")

        ttk.Separator(card, orient="horizontal").pack(fill="x", pady=10)

        # 表单容器：固定位于身份选择与登录按钮之间，
        # 学生/教师表单只在容器内切换，避免切换身份时登录按钮错位
        form_area = tk.Frame(card, bg=ui_theme.CARD)
        form_area.pack(fill="x")

        # 学生表单
        self.stu_frame = tk.Frame(form_area, bg=ui_theme.CARD)
        self.stu_frame.pack(fill="x", pady=2)
        ttk.Label(self.stu_frame, text="服务器地址：",
                  style="Card.TLabel").grid(row=0, column=0, sticky="e",
                                            padx=(2, 6), pady=5)
        _addr = "127.0.0.1"
        try:
            if os.path.exists(CFG_FILE):
                with open(CFG_FILE, "r", encoding="utf-8") as f:
                    _addr = json.load(f).get("addr") or _addr
        except Exception:
            pass
        self.var_addr = tk.StringVar(value=_addr)
        ttk.Entry(self.stu_frame, textvariable=self.var_addr,
                  width=18).grid(row=0, column=1, pady=5)
        ttk.Button(self.stu_frame, text="自动发现",
                   command=self._discover_addr).grid(row=0, column=2,
                                                     padx=(4, 0), pady=5)
        ttk.Label(self.stu_frame, text="学号：",
                  style="Card.TLabel").grid(row=1, column=0, sticky="e",
                                            padx=(2, 6), pady=5)
        self.var_sid = tk.StringVar()
        ttk.Entry(self.stu_frame, textvariable=self.var_sid,
                  width=24).grid(row=1, column=1, pady=5)
        ttk.Label(self.stu_frame, text="密码：",
                  style="Card.TLabel").grid(row=2, column=0, sticky="e",
                                            padx=(2, 6), pady=5)
        self.var_spwd = tk.StringVar()
        ttk.Entry(self.stu_frame, textvariable=self.var_spwd, width=24,
                  show="*").grid(row=2, column=1, pady=5)

        # 教师表单
        self.tea_frame = tk.Frame(form_area, bg=ui_theme.CARD)
        ttk.Label(self.tea_frame, text="账号：",
                  style="Card.TLabel").grid(row=0, column=0, sticky="e",
                                            padx=(2, 6), pady=5)
        self.var_user = tk.StringVar(value="admin")
        ttk.Entry(self.tea_frame, textvariable=self.var_user,
                  width=24).grid(row=0, column=1, pady=5)
        ttk.Label(self.tea_frame, text="密码：",
                  style="Card.TLabel").grid(row=1, column=0, sticky="e",
                                            padx=(2, 6), pady=5)
        self.var_pwd = tk.StringVar()
        ttk.Entry(self.tea_frame, textvariable=self.var_pwd, width=24,
                  show="*").grid(row=1, column=1, pady=5)

        btn_bar = tk.Frame(card, bg=ui_theme.CARD)
        btn_bar.pack(pady=(16, 6))
        ttk.Button(btn_bar, text="登  录", style="Big.TButton",
                   command=self._login).pack(side="left", padx=6)
        ttk.Button(btn_bar, text="刷脸登录", style="BigGhost.TButton",
                   command=self._face_login).pack(side="left", padx=6)

        ttk.Label(card, text="学生首次登录前，需老师先在教师端录入学号并设置密码",
                  style="CardMuted.TLabel").pack(pady=(4, 0))
        ttk.Label(card, text="默认教师账号：admin / 123456（登录后可修改）",
                  style="CardMuted.TLabel").pack()

        self._switch()
        self.root.mainloop()

    def _switch(self):
        if self.var_role.get() == "student":
            self.tea_frame.pack_forget()
            self.stu_frame.pack(fill="x", pady=2)
        else:
            self.stu_frame.pack_forget()
            self.tea_frame.pack(fill="x", pady=2)

    def _discover_addr(self):
        """自动搜索局域网内的教师端服务器地址（原学生端独立登录页的功能并入此处）"""
        prev = self.var_addr.get().strip() or "127.0.0.1"
        self.var_addr.set("正在搜索…")
        try:
            self.root.update_idletasks()
        except Exception:
            pass

        def work():
            try:
                found = proto.discover_servers(config.DISCOVERY_MAGIC,
                                               config.DISCOVERY_PORTS,
                                               timeout=2.0)
            except Exception:
                found = []

            def apply():
                if found:
                    ip, port = found[0]
                    self.var_addr.set(ip if port == config.SERVER_PORT
                                      else "%s:%d" % (ip, port))
                else:
                    self.var_addr.set(prev)
                    messagebox.showinfo(
                        "提示", "未找到服务器，请确认教师端已启动，或手动输入地址")
            try:
                self.root.after(0, apply)
            except Exception:
                pass

        threading.Thread(target=work, daemon=True).start()

    def _login(self):
        if self.var_role.get() == "teacher":
            user = self.var_user.get().strip()
            pwd = self.var_pwd.get()
            if not user or not pwd:
                messagebox.showwarning("提示", "请输入账号和密码")
                return
            if not teachers.verify(user, pwd):
                applog.warn("教师登录失败 user=%s" % user)
                messagebox.showerror("登录失败", "账号或密码错误")
                return
            applog.info("教师登录成功 user=%s" % user)
            self.root.destroy()
            import teacher_client
            teacher_client.run(user, pwd, local_server=self._auto_server)
        else:
            addr = self.var_addr.get().strip()
            sid = self.var_sid.get().strip()
            pwd = self.var_spwd.get()
            if not addr or not sid:
                messagebox.showwarning("提示", "请填写服务器地址和学号")
                return
            if not pwd.strip():
                messagebox.showwarning("提示", "请输入密码，或使用「刷脸登录」")
                return
            save_student_cfg(addr, sid)
            applog.info("学生端登录尝试 student_id=%s addr=%s" % (sid, addr))
            # 先在当前登录窗口内校验学号与密码：失败时留在本页提示，
            # 避免直接切到学生端窗口（看起来像换了一页）
            ok, info = self._student_preauth(addr, sid, pwd)
            if not ok:
                applog.warn("学生登录失败 student_id=%s" % sid)
                messagebox.showerror("登录失败", info)
                return
            self.root.destroy()
            import student_client
            student_client.run(addr, sid, pwd)

    @staticmethod
    def _student_preauth(addr_text, sid, pwd):
        """向服务器预校验学生学号与密码；返回 (是否成功, 失败提示或响应)"""
        host, port = addr_text, config.SERVER_PORT
        if ":" in addr_text:
            h, p = addr_text.rsplit(":", 1)
            try:
                port = int(p)
                host = h
            except ValueError:
                return False, "服务器地址格式应为 IP 或 IP:端口"
        try:
            s = socket.create_connection((host, port), timeout=6)
            s.settimeout(8)
            proto.send_msg(s, {"type": "student_preauth", "student_id": sid,
                               "password": pwd})
            res = proto.recv_msg(s)
            try:
                s.close()
            except Exception:
                pass
        except Exception as e:
            return False, "无法连接服务器 %s:%d\n%s" % (host, port, e)
        if res is None:
            return False, "服务器无响应，请稍后重试"
        if not res.get("ok"):
            return False, res.get("msg", "账号或密码错误")
        return True, res
    def _face_login(self):
        """刷脸登录：学生跳过学号/密码；教师识别已录入的教师人脸"""
        if self.var_role.get() == "teacher":
            self._teacher_face_login()
            return
        addr = self.var_addr.get().strip()
        self.root.destroy()
        import student_client
        student_client.run(addr, auto_face=True)

    # ---------- 教师刷脸登录 ----------
    @staticmethod
    def _identify_request(ip, port, frames):
        """连接服务器执行一次人脸识别；失败返回 None"""
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(8)
            s.connect((ip, port))
            proto.send_msg(s, {"type": "face_identify", "frames": frames})
            res = proto.recv_msg(s)
            s.close()
            return res
        except Exception:
            return None

    @staticmethod
    def _can_connect(ip, port):
        """快速探测本机是否已有服务器在监听"""
        try:
            s = socket.create_connection((ip, port), timeout=1.5)
            s.close()
            return True
        except Exception:
            return False

    def _teacher_face_login(self):
        import face_engine
        import face_ui
        import server as server_mod
        if not face_engine.available():
            messagebox.showerror("无法使用", "未安装 OpenCV，无法使用人脸功能")
            return

        def done(frames):
            if not frames:
                return
            # 采集完成后才确定服务器：优先已启动的内嵌服务器，
            # 其次局域网/本机已运行的服务器；都没有则自动在本机启动，
            # 教师刷脸登录不再依赖「先手动启动服务器」
            candidates = []
            if self._auto_server is not None and self._auto_server.is_running():
                candidates.append(("127.0.0.1", self._auto_server.port))
            else:
                candidates.extend(proto.discover_servers(
                    config.DISCOVERY_MAGIC, config.DISCOVERY_PORTS, timeout=2.0))
                if not candidates and self._can_connect("127.0.0.1",
                                                        config.SERVER_PORT):
                    candidates.append(("127.0.0.1", config.SERVER_PORT))
            if not candidates:
                try:
                    self._auto_server = server_mod.SigninServer()
                    if not self._auto_server.start():
                        self._auto_server = None
                        messagebox.showerror(
                            "启动失败", "无法在本机启动签到服务器：端口均被占用，"
                                       "请关闭占用程序后重试")
                        return
                except Exception as e:
                    self._auto_server = None
                    messagebox.showerror("启动失败", "启动本地服务器异常：%s" % e)
                    return
                candidates = [("127.0.0.1", self._auto_server.port)]
            res = None
            used_addr = None
            for ip, port in candidates:
                res = self._identify_request(ip, port, frames)
                if res is not None:
                    used_addr = "%s:%d" % (ip, port)
                    break
            if res is None:
                messagebox.showwarning("连接失败", "无法连接签到服务器，请稍后重试")
                return
            if not res.get("ok"):
                messagebox.showwarning("识别失败",
                                       res.get("msg", "未能识别到已录入的教师"))
                return
            if res.get("role") != "teacher":
                messagebox.showinfo(
                    "提示", "识别到的是学生人脸（%s），请切换「学生」身份登录"
                    % res.get("name", ""))
                return
            account = res.get("teacher", "")
            token = res.get("face_token", "")
            self.root.destroy()
            teacher_client.run(account, None, face_token=token,
                               local_server=self._auto_server,
                               server_addr=used_addr)

        face_ui.show_capture(
            self.root, "教师刷脸登录", "identify", done,
            hint="请正对摄像头，点「确认」后自动采集 3 帧；"
                 "识别为已录入的教师账号即可直接进入教师端")


def _ver_tuple(v):
    """把 '1.5.0' 之类的版本号转成可比较的整数元组"""
    out = []
    for part in str(v or "").replace("-", ".").split("."):
        digits = "".join(ch for ch in part if ch.isdigit())
        out.append(int(digits) if digits else 0)
    while len(out) < 3:
        out.append(0)
    return tuple(out)


def check_update(root):
    """检查程序同目录下 update.json 是否有新版本提示（存在且更高时提示一次）"""
    path = config.UPDATE_INFO_FILE
    if not os.path.exists(path):
        return
    try:
        with open(path, "r", encoding="utf-8") as f:
            info = json.load(f)
        new_ver = str(info.get("version", "")).strip()
        if not new_ver or _ver_tuple(new_ver) <= _ver_tuple(config.APP_VERSION):
            return
        seen_file = os.path.join(config.DATA_DIR, "update_seen.txt")
        seen = ""
        if os.path.exists(seen_file):
            with open(seen_file, "r", encoding="utf-8") as f:
                seen = f.read().strip()
        if seen == new_ver:
            return
        note = str(info.get("note", "") or "请使用新版本程序文件替换当前版本。")
        applog.info("发现新版本 v%s（当前 v%s）" % (new_ver, config.APP_VERSION))
        messagebox.showinfo(
            "发现新版本",
            "当前版本：v%s\n新版本：v%s\n\n%s" % (
                config.APP_VERSION, new_ver, note), parent=root)
        try:
            with open(seen_file, "w", encoding="utf-8") as f:
                f.write(new_ver)
        except Exception:
            pass
    except Exception as e:
        applog.warn("检查更新失败：%s" % e)


def _show_qr_window(urls, qr_path, on_stop):
    """用 Tk 直接显示二维码，避免依赖系统默认图片查看器。"""
    import tkinter as tk
    from PIL import Image, ImageTk

    root = tk.Tk()
    root.title("手机教师端 · 扫码进入")
    root.configure(bg="#ffffff")
    root.resizable(False, False)
    try:
        root.iconbitmap(config.resource_path("app.ico"))
    except Exception:
        pass

    img = Image.open(qr_path).resize((280, 280), Image.NEAREST)
    photo = ImageTk.PhotoImage(img)
    lbl_img = tk.Label(root, image=photo, bg="#ffffff")
    lbl_img.image = photo
    lbl_img.pack(padx=26, pady=(20, 10))

    tk.Label(root, text="手机扫码进入教师管理", bg="#ffffff",
             font=("微软雅黑", 13, "bold")).pack()
    var_url = tk.StringVar(value=urls[0])
    tk.Label(root, textvariable=var_url, bg="#ffffff", fg="#2563eb",
             font=("Consolas", 11)).pack(pady=(6, 4))
    tk.Label(root,
             text="手机与教师电脑连接同一 Wi-Fi，浏览器菜单可“添加到主屏幕”\n"
                  "关闭本窗口不会停止后台服务",
             bg="#ffffff", fg="#64748b", font=("微软雅黑", 9),
             justify="center").pack(pady=(0, 12))

    bar = tk.Frame(root, bg="#ffffff")
    bar.pack(pady=(0, 18))
    btn_copy = tk.Button(bar, text="复制地址", width=10)
    btn_copy.pack(side="left", padx=6)

    def copy_url():
        try:
            root.clipboard_clear()
            root.clipboard_append(var_url.get())
            btn_copy.config(text="已复制")
        except Exception:
            pass

    btn_copy.config(command=copy_url)
    tk.Button(bar, text="关闭窗口", width=10,
              command=root.destroy).pack(side="left", padx=6)

    def stop_service():
        try:
            on_stop()
        finally:
            root.destroy()

    tk.Button(bar, text="停止服务", width=10,
              command=stop_service).pack(side="left", padx=6)

    root.update_idletasks()
    w, h = root.winfo_width(), root.winfo_height()
    root.geometry("+%d+%d" % ((root.winfo_screenwidth() - w) // 2,
                              max(40, (root.winfo_screenheight() - h) // 3)))
    root.mainloop()


def run_mobile_server(show_qr=False):
    """无教师窗口的后台模式：启动签到服务与手机管理网页。"""
    import threading
    import urllib.request

    # 已运行时不重复启动，避免多个后台实例同时写同一套数据
    web_port = None
    for port in config.MOBILE_WEB_PORT_CANDIDATES:
        try:
            with urllib.request.urlopen(
                    "http://127.0.0.1:%d/manifest.json" % port,
                    timeout=0.4) as resp:
                info = json.loads(resp.read().decode("utf-8"))
            if info.get("name") == "科创生签到系统教师端":
                web_port = port
                break
        except Exception:
            pass
    srv = None
    if web_port is None:
        import server as server_mod
        srv = server_mod.SigninServer()
        if not srv.start():
            applog.error("手机管理后台启动失败：签到服务端口均被占用")
            return 1
        if srv.mobile_web is None or not srv.mobile_web.is_running():
            applog.error("手机管理后台启动失败：手机网页端口均被占用")
            srv.stop()
            return 1
        web_port = srv.mobile_web.port

    ips = proto.get_local_ips() or ["127.0.0.1"]
    urls = ["http://%s:%d/" % (ip, web_port) for ip in ips]
    text = ("科创生签到系统 - 手机教师端\n\n"
            "手机与教师电脑连接同一 Wi-Fi，使用浏览器打开：\n"
            + "\n".join(urls)
            + "\n\n建议添加到手机主屏幕，之后直接点击图标进入。\n"
              "教师电脑需保持开机；手机网页不会打开电脑教师端窗口。\n")
    qr_path = os.path.join(config.BASE_DIR, "手机管理二维码.png")
    try:
        with open(os.path.join(config.BASE_DIR, "手机管理地址.txt"),
                  "w", encoding="utf-8-sig") as f:
            f.write(text)
        import qrcode
        qrcode.make(urls[0]).save(qr_path)
        applog.info("手机管理入口已生成：%s" % urls[0])
    except Exception as e:
        applog.warn("生成手机管理入口文件失败：%s" % e)

    if show_qr:
        try:
            _show_qr_window(urls, qr_path,
                            srv.stop if srv is not None else (lambda: None))
        except Exception as e:
            applog.warn("显示二维码窗口失败：%s" % e)

    if srv is None:
        return 0
    applog.info("手机管理后台运行中，无需打开教师端窗口")
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        srv.stop()
    return 0


if __name__ == "__main__":
    import sys
    # 初始化日志（清理 7 天前旧日志并记录启动）
    try:
        applog.setup()
    except Exception:
        pass
    # 每天首次启动自动备份数据（失败不影响使用）
    try:
        backup.daily_backup()
    except Exception:
        pass
    if "--mobile-server" in sys.argv:
        sys.exit(run_mobile_server(show_qr="--show-qr" in sys.argv))
    LoginWindow()
