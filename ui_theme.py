# -*- coding: utf-8 -*-
"""统一界面外观：现代浅色主题 + 放大字体
所有窗口在创建控件前调用 apply(root) 即全局生效；
需要强调的按钮使用 Accent/Danger/Success 等样式。
"""
from tkinter import font as tkfont
from tkinter import ttk
import tkinter as tk

FONT_FAMILY = "微软雅黑"
BASE_SIZE = 11

# ---- 配色 ----
BG = "#F5F7FB"           # 页面背景
CARD = "#FFFFFF"         # 卡片/输入区背景
TEXT = "#1F2937"         # 主文字
MUTED = "#6B7280"        # 次要文字
BORDER = "#DCE3EC"       # 边框
SOFT = "#EDF1F7"         # 浅色填充（表头/页签）
PRIMARY = "#2563EB"      # 主色
PRIMARY_DARK = "#1D4ED8"
SUCCESS = "#16A34A"
WARN = "#D97706"
DANGER = "#DC2626"
ROW_ALT = "#F8FAFD"      # 表格斑马纹


def apply(root, base_size=BASE_SIZE):
    # 覆盖 Tk 默认命名字体，未显式指定字体的控件同步变大
    for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont",
                 "TkHeadingFont", "TkCaptionFont", "TkTooltipFont"):
        try:
            tkfont.nametofont(name).configure(family=FONT_FAMILY,
                                              size=base_size)
        except Exception:
            pass
    try:
        tkfont.nametofont("TkFixedFont").configure(size=base_size)
    except Exception:
        pass

    style = ttk.Style(root)
    try:
        style.theme_use("clam")     # 可定制性更好的基础主题
    except Exception:
        pass

    root.configure(bg=BG)
    root.option_add("*Font", (FONT_FAMILY, base_size))
    root.option_add("*Listbox.Font", (FONT_FAMILY, base_size))
    root.option_add("*Text.Font", (FONT_FAMILY, base_size))
    root.option_add("*Entry.Font", (FONT_FAMILY, base_size))
    root.option_add("*TCombobox*Listbox.Font", (FONT_FAMILY, base_size))

    # ---- 基础容器与文字 ----
    style.configure(".", font=(FONT_FAMILY, base_size))
    style.configure("TFrame", background=BG)
    style.configure("TLabel", background=BG, foreground=TEXT)
    style.configure("TLabelframe", background=BG, bordercolor=BORDER,
                    relief="solid", borderwidth=1)
    style.configure("TLabelframe.Label", background=BG, foreground=TEXT,
                    font=(FONT_FAMILY, base_size, "bold"))
    style.configure("TRadiobutton", background=BG, foreground=TEXT)
    style.configure("TCheckbutton", background=BG, foreground=TEXT)

    # 白色卡片（登录框、信息面板）
    style.configure("Card.TFrame", background=CARD)
    style.configure("Card.TLabel", background=CARD, foreground=TEXT)
    style.configure("CardMuted.TLabel", background=CARD, foreground=MUTED)
    style.configure("Card.TRadiobutton", background=CARD, foreground=TEXT)
    style.configure("Card.TCheckbutton", background=CARD, foreground=TEXT)

    # 顶部标题栏
    style.configure("Header.TFrame", background=CARD)
    style.configure("Header.TLabel", background=CARD, foreground=TEXT)
    style.configure("Title.TLabel", background=CARD, foreground=TEXT,
                    font=(FONT_FAMILY, 17, "bold"))
    style.configure("Subtitle.TLabel", background=CARD, foreground=MUTED,
                    font=(FONT_FAMILY, base_size - 1))
    style.configure("Muted.TLabel", background=BG, foreground=MUTED)
    style.configure("Accent.TLabel", background=BG, foreground=PRIMARY)
    style.configure("PageTitle.TLabel", background=BG, foreground=TEXT,
                    font=(FONT_FAMILY, 18, "bold"))
    style.configure("PageSub.TLabel", background=BG, foreground=MUTED)

    # ---- 按钮 ----
    style.configure("TButton", font=(FONT_FAMILY, base_size),
                    padding=(12, 7), relief="flat", borderwidth=1,
                    bordercolor=BORDER, background=CARD, foreground=TEXT,
                    focusthickness=0)
    style.map("TButton",
              background=[("disabled", SOFT), ("pressed", SOFT),
                          ("active", "#F1F4F9")],
              foreground=[("disabled", "#9CA3AF")])

    def filled(name, bg, active, fg="#FFFFFF"):
        style.configure(name, background=bg, foreground=fg,
                        bordercolor=bg, relief="flat",
                        font=(FONT_FAMILY, base_size))
        style.map(name,
                  background=[("disabled", "#CBD5E1"), ("pressed", active),
                              ("active", active)],
                  foreground=[("disabled", "#F1F5F9")])

    filled("Accent.TButton", PRIMARY, PRIMARY_DARK)
    filled("Success.TButton", SUCCESS, "#15803D")
    filled("Warn.TButton", WARN, "#B45309")
    filled("Danger.TButton", DANGER, "#B91C1C")

    # 大按钮（登录/刷脸登录等主操作）
    for name, bg, active, fg in (
            ("Big.TButton", PRIMARY, PRIMARY_DARK, "#FFFFFF"),
            ("BigGhost.TButton", SOFT, "#E2E8F2", TEXT)):
        style.configure(name, font=(FONT_FAMILY, base_size + 2, "bold"),
                        padding=(22, 12), relief="flat", borderwidth=1,
                        bordercolor=BORDER, background=bg, foreground=fg)
        style.map(name,
                  background=[("pressed", active), ("active", active),
                              ("disabled", "#CBD5E1")],
                  foreground=[("disabled", "#E5E7EB")])

    # ---- 输入类 ----
    style.configure("TEntry", fieldbackground=CARD, foreground=TEXT,
                    bordercolor=BORDER, lightcolor=BORDER, darkcolor=BORDER,
                    insertcolor=TEXT, padding=(6, 5))
    style.map("TEntry", bordercolor=[("focus", PRIMARY)],
              lightcolor=[("focus", PRIMARY)], darkcolor=[("focus", PRIMARY)])
    style.configure("TCombobox", fieldbackground=CARD, background=CARD,
                    foreground=TEXT, bordercolor=BORDER, arrowcolor=MUTED,
                    padding=(6, 4))
    style.map("TCombobox", bordercolor=[("focus", PRIMARY)],
              fieldbackground=[("readonly", CARD)])

    # ---- 页签 ----
    style.configure("TNotebook", background=BG, borderwidth=0,
                    tabmargins=(2, 6, 2, 0))
    style.configure("TNotebook.Tab", font=(FONT_FAMILY, base_size),
                    padding=(18, 8), background=SOFT, foreground=MUTED,
                    borderwidth=0)
    style.map("TNotebook.Tab",
              background=[("selected", CARD), ("active", "#E4EAF3")],
              foreground=[("selected", PRIMARY), ("active", TEXT)],
              expand=[("selected", (0, 0, 0, 1))])

    # ---- 表格 ----
    style.configure("Treeview", font=(FONT_FAMILY, base_size),
                    rowheight=int(base_size * 2.5), background=CARD,
                    fieldbackground=CARD, foreground=TEXT, borderwidth=0,
                    relief="flat")
    style.map("Treeview",
              background=[("selected", "#DBEAFE")],
              foreground=[("selected", TEXT)])
    style.configure("Treeview.Heading", font=(FONT_FAMILY, base_size, "bold"),
                    background=SOFT, foreground=TEXT, relief="flat",
                    padding=(8, 6), borderwidth=0)
    style.map("Treeview.Heading", background=[("active", "#E2E8F2")])

    style.configure("TSeparator", background=BORDER)
    style.configure("Vertical.TScrollbar", background=SOFT,
                    troughcolor=BG, bordercolor=BG, arrowcolor=MUTED)
    return style


def zebra(tree, alt=ROW_ALT):
    """给表格加斑马纹（在填充数据后调用）"""
    try:
        tree.tag_configure("_odd", background=alt)
        for idx, iid in enumerate(tree.get_children()):
            tree.item(iid, tags=("_odd",) if idx % 2 else ())
    except Exception:
        pass


def slide_in(widget, offset=18, steps=7, interval=15):
    """内容从下方轻微滑入（占满父容器），用于切换板块/界面时的过渡动画"""
    try:
        widget.place(relx=0, rely=0, relwidth=1, relheight=1, y=offset)
    except Exception:
        return

    def cancel(event=None):
        aid = getattr(widget, "_slide_after", None)
        if aid is not None:
            try:
                widget.after_cancel(aid)
            except Exception:
                pass
            widget._slide_after = None

    if not getattr(widget, "_slide_bound", False):
        widget.bind("<Destroy>", cancel, add="+")
        widget._slide_bound = True

    def step(i):
        try:
            if not widget.winfo_exists():
                return
            widget.place_configure(y=int(offset * (steps - i) / steps))
            if i < steps:
                widget._slide_after = widget.after(
                    interval, lambda: step(i + 1))
            else:
                widget._slide_after = None
        except Exception:
            pass

    try:
        widget._slide_after = widget.after(interval, lambda: step(1))
    except Exception:
        pass


def card(parent, padx=22, pady=18):
    """白色卡片容器（带细边框），返回 tk.Frame"""
    outer = tk.Frame(parent, bg=BORDER)
    inner = tk.Frame(outer, bg=CARD)
    inner.pack(fill="both", expand=True, padx=1, pady=1)
    return outer, inner
