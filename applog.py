# -*- coding: utf-8 -*-
"""运行日志：按天写入 数据/logs/app_YYYYMMDD.log，自动清理 7 天前日志"""
import os
import time
import threading
import traceback

import config

_lock = threading.Lock()


def _log_path():
    return os.path.join(config.LOG_DIR,
                        "app_%s.log" % time.strftime("%Y%m%d"))


def log(msg, level="INFO"):
    try:
        os.makedirs(config.LOG_DIR, exist_ok=True)
        line = "[%s] [%s] %s\n" % (
            time.strftime("%Y-%m-%d %H:%M:%S"), level, msg)
        with _lock:
            with open(_log_path(), "a", encoding="utf-8") as f:
                f.write(line)
    except Exception:
        pass


def info(msg):
    log(msg, "INFO")


def warn(msg):
    log(msg, "WARN")


def error(msg, exc=None):
    if exc is not None:
        msg = "%s\n%s" % (msg, "".join(
            traceback.format_exception(type(exc), exc, exc.__traceback__)))
    log(msg, "ERROR")


def cleanup(days=7):
    """删除超过保留天数的旧日志"""
    try:
        if not os.path.isdir(config.LOG_DIR):
            return
        cutoff = time.time() - days * 86400
        for name in os.listdir(config.LOG_DIR):
            if not (name.startswith("app_") and name.endswith(".log")):
                continue
            p = os.path.join(config.LOG_DIR, name)
            try:
                if os.path.getmtime(p) < cutoff:
                    os.remove(p)
            except Exception:
                pass
    except Exception:
        pass


def install_tk(root):
    """把界面回调里的未捕获异常写入日志，避免静默丢失"""
    def _report(exc, val, tb):
        try:
            log("界面异常: %s" % "".join(
                traceback.format_exception(exc, val, tb)), "ERROR")
        except Exception:
            pass
        try:
            import tkinter.messagebox as mb
            mb.showerror("程序异常", "操作出现异常：%s\n详情已写入日志目录：\n%s"
                         % (val, config.LOG_DIR))
        except Exception:
            pass
    root.report_callback_exception = _report


def list_log_days():
    """返回可用的日志日期列表（YYYYMMDD），从新到旧"""
    out = []
    try:
        if os.path.isdir(config.LOG_DIR):
            for name in os.listdir(config.LOG_DIR):
                if not (name.startswith("app_") and name.endswith(".log")):
                    continue
                day = name[4:-4]
                if len(day) == 8 and day.isdigit():
                    out.append(day)
    except Exception:
        pass
    return sorted(out, reverse=True)


def read_log(day=None, max_lines=5000):
    """读取指定日期（YYYYMMDD）的日志行；不指定则读今天"""
    day = str(day or time.strftime("%Y%m%d")).replace("-", "").strip()
    path = os.path.join(config.LOG_DIR, "app_%s.log" % day)
    try:
        if not os.path.isfile(path):
            return []
        with _lock:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                lines = f.read().splitlines()
        if max_lines and len(lines) > max_lines:
            lines = lines[-max_lines:]
        return lines
    except Exception:
        return []


def setup():
    """启动时调用：清理旧日志并记录启动信息"""
    cleanup()
    info("程序启动 v%s" % config.APP_VERSION)
