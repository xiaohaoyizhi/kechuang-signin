# -*- coding: utf-8 -*-
"""人脸采集对话框：摄像头预览、人脸检测框、采集样本

模式：
- enroll  连续采集 required 张样本，采满后回调 on_done(frames)
- verify/identify  采集 1 帧后回调 on_done(frames)
"""
import time
import base64
import threading
import tkinter as tk
from tkinter import ttk

try:
    import cv2
    import numpy as np
    from PIL import Image, ImageTk
    _HAS_UI = True
except Exception:
    cv2 = None
    np = None
    Image = None
    ImageTk = None
    _HAS_UI = False

import config
import face_engine

PREVIEW_W, PREVIEW_H = 480, 360


class FaceCaptureDialog:
    def __init__(self, parent, title, mode, on_done, required=None,
                 hint="", auto=False, on_cancel=None):
        self.parent = parent
        self.mode = mode
        self.on_done = on_done
        self.auto = auto
        self.on_cancel = on_cancel
        self._finished = False
        if mode == "enroll":
            self.required = required or config.FACE_SAMPLES
        else:
            self.required = config.FACE_CAPTURE_FRAMES
        self.frames = []
        self._capturing = False
        self._tries = 0
        self.running = True
        self.cap = None
        self.last_frame = None
        self.face_count = 0
        self._photo = None

        self.win = tk.Toplevel(parent)
        self.win.title(title)
        self.win.geometry("520x500")
        self.win.resizable(False, False)
        self.win.protocol("WM_DELETE_WINDOW", self.close)
        self.lbl_video = tk.Label(self.win, bg="#111", width=PREVIEW_W,
                                  height=PREVIEW_H)
        self.lbl_video.pack(pady=(10, 4))
        self.lbl_status = ttk.Label(self.win, text="正在打开摄像头…",
                                    foreground="gray")
        self.lbl_status.pack()
        if hint:
            ttk.Label(self.win, text=hint, foreground="gray",
                      wraplength=460).pack(pady=(2, 0))
        bar = ttk.Frame(self.win)
        bar.pack(pady=10)
        if mode == "enroll":
            self.btn_capture = ttk.Button(bar, text="采集（0/%d）" % self.required,
                                          command=self.capture)
        else:
            self.btn_capture = ttk.Button(bar, text="确认",
                                          command=self.capture)
        self.btn_capture.pack(side="left", padx=8)
        ttk.Button(bar, text="取消", command=self.close).pack(side="left", padx=8)
        if not _HAS_UI:
            self.lbl_status.config(text="未安装 OpenCV/Pillow，无法使用摄像头",
                                   foreground="red")
            self.btn_capture.config(state="disabled")
            return
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    # ---------- 视频循环（后台线程） ----------
    def _loop(self):
        cap = cv2.VideoCapture(config.FACE_CAMERA_INDEX, cv2.CAP_DSHOW)
        if not cap.isOpened():
            cap.release()
            cap = cv2.VideoCapture(config.FACE_CAMERA_INDEX)
        self.cap = cap
        if not cap.isOpened():
            self._after_status("无法打开摄像头（可能被其它程序占用）", "red")
            if self.auto:
                try:
                    self.win.after(0, self._finish)
                except Exception:
                    pass
            return
        cascade = cv2.CascadeClassifier(
            cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
        self._after_status("请正对摄像头", "#0a7")
        if self.auto:
            try:
                self.win.after(800, self.capture)
            except Exception:
                return
        while self.running:
            ok, frame = cap.read()
            if not ok:
                time.sleep(0.05)
                continue
            frame = cv2.flip(frame, 1)
            self.last_frame = frame
            disp = frame.copy()
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            faces = cascade.detectMultiScale(gray, scaleFactor=1.15,
                                             minNeighbors=5, minSize=(80, 80))
            self.face_count = len(faces)
            for (x, y, w, h) in faces:
                cv2.rectangle(disp, (x, y), (x + w, y + h), (0, 220, 0), 2)
            try:
                self.win.after(0, self._show, disp)
            except Exception:
                break
            time.sleep(0.03)
        try:
            cap.release()
        except Exception:
            pass

    def _show(self, bgr):
        """在主线程中把画面渲染到 Label"""
        try:
            rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
            img = Image.fromarray(rgb)
            img.thumbnail((PREVIEW_W, PREVIEW_H))
            self._photo = ImageTk.PhotoImage(img)
            self.lbl_video.config(image=self._photo)
        except Exception:
            pass

    def _after_status(self, text, color="gray"):
        try:
            self.win.after(0, lambda: self.lbl_status.config(
                text=text, foreground=color))
        except Exception:
            pass

    # ---------- 采集 ----------
    def capture(self):
        if self.mode != "enroll":
            # 非录入模式：自动连续采集多帧后一次提交，提高识别成功率
            if self._capturing:
                return
            self._capturing = True
            self._tries = 0
            self.frames = []
            self.btn_capture.config(state="disabled", text="采集中…")
            self._capture_step()
            return
        if self.last_frame is None:
            self.lbl_status.config(text="摄像头尚未就绪，请稍候", foreground="red")
            return
        if self.face_count == 0:
            self.lbl_status.config(text="未检测到人脸，请正对摄像头", foreground="red")
            return
        ok, buf = cv2.imencode(".jpg", self.last_frame,
                               [cv2.IMWRITE_JPEG_QUALITY, 88])
        if not ok:
            return
        self.frames.append(base64.b64encode(buf.tobytes()).decode("ascii"))
        n = len(self.frames)
        self.btn_capture.config(text="采集（%d/%d）" % (n, self.required))
        self.lbl_status.config(text="已采集 %d 张，请稍微转动头部再采"
                                    % n, foreground="#0a7")
        if n >= self.required:
            self._finish()

    def _capture_step(self):
        if not self.running:
            return
        if self.last_frame is not None and self.face_count > 0:
            ok, buf = cv2.imencode(".jpg", self.last_frame,
                                   [cv2.IMWRITE_JPEG_QUALITY, 88])
            if ok:
                self.frames.append(
                    base64.b64encode(buf.tobytes()).decode("ascii"))
        n = len(self.frames)
        self.lbl_status.config(text="识别中，已采集 %d/%d 帧…" % (n, self.required),
                               foreground="#0a7")
        if n >= self.required:
            self._finish()
            return
        self._tries += 1
        if self._tries > self.required * 12:
            if self.frames:
                self._finish()
            else:
                if self.auto:
                    self._finish()
                else:
                    self._capturing = False
                    self.btn_capture.config(state="normal", text="确认")
                    self.lbl_status.config(text="未检测到人脸，请正对摄像头后重试",
                                           foreground="red")
            return
        self.win.after(220, self._capture_step)

    def _finish(self):
        self._finished = True
        frames = list(self.frames)
        callback = self.on_done
        self.close()
        try:
            callback(frames)
        except Exception:
            pass

    def close(self):
        self.running = False
        cancelled = not self._finished
        if cancelled:
            self._finished = True
        try:
            self.win.destroy()
        except Exception:
            pass
        if cancelled and self.on_cancel is not None:
            try:
                self.on_cancel()
            except Exception:
                pass


def show_capture(parent, title, mode, on_done, required=None, hint="",
                 auto=False, on_cancel=None):
    """打开人脸采集对话框；camera 不可用时提示"""
    if not face_engine.available():
        from tkinter import messagebox
        messagebox.showerror("无法使用", "未安装 OpenCV，无法使用人脸功能")
        return None
    return FaceCaptureDialog(parent, title, mode, on_done, required, hint,
                             auto=auto, on_cancel=on_cancel)
