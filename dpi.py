# -*- coding: utf-8 -*-
"""Windows UI 环境适配：DPI 感知 + 深色主题。
enable() 必须先于 tk.Tk() 调用；感知后 tkinter 按真 DPI 自动放大
点数字体。非 Windows 或声明失败时安全降级（维持旧的不缩放行为）。

主题单路径：webui 建隐藏 Tk 根后调 apply_theme(root)——sv-ttk dark
（Win11 观感）+ 集中命名 style。sv_ttk 缺失/初始化失败直接抛异常，
无任何回退。产品可见界面=webapp（WebView2），Tk 根仅承载业务栈。"""
import ctypes
import sys
import sv_ttk
import tkinter as tk
import tkinter.ttk as ttk

# 深色主题调色板。底色系=sv-ttk dark 原生值（取自 theme/dark.tcl 与
# spritesheet_dark 实测采样），状态语义色保留原值。
BG = "#1c1c1c"        # 窗口底（sv-ttk -bg；卡片同色=扁平设计）
FG = "#fafafa"        # 主文字（sv-ttk -fg）
MUT = "#9e9e9e"       # 弱化文字（暗场远距仍可读的弱化档）
C_OK = "#5ad469"      # 绿：正常/自动
C_WARN = "#f5b944"    # 黄：警告/手动
C_ERR = "#ff5c5c"     # 红：错误/未知
LOG_FG = "#b8b8b8"    # 日志正文：比主文字暗一档（黑匣子不该抢视觉权重）


def enable():
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()  # Win8.1 以前
        except Exception:
            pass


def apply_theme(root):
    """整主题入口：sv-ttk dark + 集中命名 style。在 tk.Tk() 建立后、
    控件构建前调用一次。sv_ttk 缺失/初始化失败直接抛异常——单路径。"""
    sv_ttk.set_theme("dark", root)
    s = ttk.Style(root)
    # sv-ttk 的命名字体全是 Segoe UI Variable 系：西文窄字形、中文无字
    # 形回退宋体，且负像素字号不随 DPI 缩放；TEntry/TCombobox/TSpinbox
    # 还在 <<ThemeChanged>> 时把 widget font 强制回 SunValleyBodyFont、
    # style "." 也挂着它——style/widget 级配置都会被盖。断根处只有一
    # 个：reconfigure 这批命名字体对象本身（点数字号随 tk scaling 缩放）。
    for fname, size in (
            ("SunValleyCaptionFont", 9),
            ("SunValleyBodyFont", 10),
            ("SunValleyBodyStrongFont", 10),
            ("SunValleyBodyLargeFont", 13),
            ("SunValleySubtitleFont", 14),
            ("SunValleyTitleFont", 20),
            ("SunValleyTitleLargeFont", 28),
            ("SunValleyDisplayFont", 36),
    ):
        try:
            root.tk.call("font", "configure", fname,
                         "-family", "Microsoft YaHei UI", "-size", size)
        except tk.TclError:
            pass            # 版本演进字体名缺失：略过，style 已显式钉雅黑
    # 全族默认字体：演出暗场/远距/余光可读，正文 10pt（9pt 实机观感
    # 偏小）。ttk 主体经 "." 继承，ttk 默认西文字体（Segoe UI Variable
    # 系）比雅黑窄小，统一钉回雅黑族防混族；Combobox 弹出列表是 classic
    # Listbox，不吃 ttk style，走 option_add 同步。
    base_font = ("Microsoft YaHei UI", 10)
    s.configure(".", font=base_font)
    root.option_add("*TCombobox*Listbox.font", base_font)
    # Labelframe 标题与正文同族同档弱化色（sv-ttk 默认 SunValleyCaptionFont
    # 为西文窄字体，与全窗 YaHei 混族且偏小）
    s.configure("TLabelframe.Label",
                font=base_font, foreground=MUT)
    # 状态文字命名 style（语义族名/lookup 承担）。TLabel 族 style fg 在
    # sv-ttk 下只进 lookup 不参与绘制，消费端须同时写 widget 级 foreground
    for name, color in (("Ok", C_OK), ("Warn", C_WARN), ("Err", C_ERR),
                        ("Dim", MUT), ("Log", LOG_FG)):
        s.configure("%s.TLabel" % name, foreground=color)
