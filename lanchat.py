#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
LANChat v5 — 局域网聊天工具（纯 P2P，无独立服务端）

v5 新增：
- 左侧工具箱：一键启动 CS1.6（启动时后台解析默认链接并下载解压到程序同目录）
- 左侧工具箱：一键关闭极域电子教室（taskkill /F /IM 进程名）
"""
import os
import queue
import socket
import subprocess
import sys
import time
import tomllib
import uuid
import tkinter as tk
from tkinter import messagebox, scrolledtext

from lanchat_downloader import CSDownloader
from lanchat_network import ChatNode, HistoryStore

# ============================== 全局配置 ==============================
# 用户可配置项统一由同目录的 config.toml 提供；这里只保留协议与平台相关的固定常量
APP_MAGIC = "LANCHAT-V5"
GROUP_CONV = "__group__"
_CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0
TOAST_MS = 4200          # Toast 自动消失时间（毫秒）
MAX_TOASTS = 4           # 同屏最多同时显示的 Toast 数
MAX_NOTIFICATIONS = 100  # 通知中心最多保留的条数
NOTIF_PANEL_MAX_H = 280  # 通知面板列表区域最大高度（逻辑像素）

# ============================== DPI 缩放适配 ==============================
# Windows 高分屏下 Tk 只会按 DPI 放大字体，不会放大窗口 / 边距 / 控件宽高
# 等像素尺寸，导致窗口偏小、控件巨大而无法操作。
# 这里按 DPI 倍率统一换算所有固定像素值，使布局与字体同步缩放。
UI_SCALE = 1.0
MAX_UI_SCALE = 3.0


def detect_ui_scale(root):
    """根据 Tk 报告的实际 DPI 计算界面缩放倍率（96 DPI = 1.0 倍）。"""
    try:
        dpi = float(root.winfo_fpixels("1i"))
    except (tk.TclError, ValueError, AttributeError):
        return 1.0
    if dpi <= 0:
        return 1.0
    return max(1.0, min(dpi / 96.0, MAX_UI_SCALE))


def px(value):
    """把界面逻辑像素换算为当前 DPI 下的实际像素。"""
    return int(round(value * UI_SCALE))


def fit_window_size(root, width, height, min_width, min_height):
    """按缩放倍率换算窗口与最小尺寸，并限制在当前屏幕可用范围内。"""
    w, h = px(width), px(height)
    try:
        screen_w = int(root.winfo_screenwidth())
        screen_h = int(root.winfo_screenheight())
    except (tk.TclError, AttributeError):
        screen_w = screen_h = 0
    if screen_w > 0 and screen_h > 0:
        w = min(w, max(1, screen_w - px(48)))
        h = min(h, max(1, screen_h - px(96)))
    min_w = min(px(min_width), w)
    min_h = min(px(min_height), h)
    return w, h, min_w, min_h


def base_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


BASE_DIR = base_dir()
CONFIG_PATH = os.path.join(BASE_DIR, "config.toml")

DEFAULT_CS_SHARE_URL = "https://yjl214.lanzn.com/b00ybnm58f"
DEFAULT_CS_SHARE_PASSWORD = "45yz"

DEFAULT_CONFIG = f"""# LANChat 配置文件
# 修改后重启程序生效。文件需与 lanchat.py（或 lanchat.exe）放在同一目录。

[network]
# 局域网发现使用的 UDP 端口；同一局域网内的所有机器必须一致
discovery_port = 37020
# 心跳广播间隔（秒）
heartbeat_interval = 2.5
# 超过该秒数收不到对方心跳就视为离线
peer_timeout = 15.0

[ui]
# 界面字体，需为系统已安装的字体
font = "Microsoft YaHei UI"
# 每个会话最多保留的历史消息条数
max_history = 1000

[cs]
# 内置 CS1.6 安装包的 7z 直链（http/https）；填写后优先使用，忽略下方蓝奏云分享配置
archive_url = ""
# 蓝奏云分享链接（文件夹 /b<id> 或多文件分享页）；archive_url 留空时使用
share_url = "{DEFAULT_CS_SHARE_URL}"
# 蓝奏云分享提取码（也可写在 share_url 的 ?pwd= 中）
share_password = "{DEFAULT_CS_SHARE_PASSWORD}"
# 分卷文件名正则（第一个数字捕获组为卷号）；留空自动识别 .001 / _1.zip / part1.rar 等
volume_pattern = ""
# 可选：额外 Cookie（原始字符串）；一般无需填写，acw_sc__v2 挑战会自动求解
cookies = ""
# 下载的压缩包文件名（多分卷时自动命名为 <archive_name>.001/.002/...）
archive_name = "CS1_6.7z"
# 解压后的目录名
dir_name = "CS1_6"
# 解压目录中的启动程序，按顺序查找
exe_names = ["!!启动游戏.exe", "cs1.6.exe", "hl.exe"]
# 解压完成的标记文件名
stamp_name = ".extracted"

[processes]
# 点击「关闭极域」时逐个用 taskkill /F /IM 结束的进程名
targets = ["StudentMain.exe", "TopDomained.exe", "TopDomino.exe"]

[paths]
# 数据目录（聊天记录等）；留空表示程序目录下的 data
# Windows 路径的反斜杠需写成 \\，或直接使用 /，例如 "D:/lanchat-data"
data_dir = ""
"""

try:
    if not os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH, "w", encoding="utf-8") as _config_file:
            _config_file.write(DEFAULT_CONFIG)
    with open(CONFIG_PATH, "rb") as _config_file:
        _config = tomllib.load(_config_file)
    DISCOVERY_PORT = int(_config["network"]["discovery_port"])
    HEARTBEAT_INTERVAL = float(_config["network"]["heartbeat_interval"])
    PEER_TIMEOUT = float(_config["network"]["peer_timeout"])
    FONT = str(_config["ui"]["font"])
    MAX_HISTORY = int(_config["ui"]["max_history"])
    _cs_config = _config.get("cs", {}) or {}
    CS_ARCHIVE_URL = str(_cs_config.get("archive_url", "") or "")
    _share_url_raw = str(_cs_config.get("share_url", "") or "").strip()
    if _share_url_raw:
        CS_SHARE_URL = _share_url_raw
        CS_SHARE_PASSWORD = str(_cs_config.get("share_password", "") or "")
    else:
        CS_SHARE_URL = DEFAULT_CS_SHARE_URL
        CS_SHARE_PASSWORD = str(_cs_config.get("share_password", "")
                                or DEFAULT_CS_SHARE_PASSWORD)
    CS_VOLUME_PATTERN = str(_cs_config.get("volume_pattern", "") or "")
    CS_COOKIES = str(_cs_config.get("cookies", "") or "")
    CS_ARCHIVE_NAME = str(_cs_config.get("archive_name", "CS1_6.7z")
                          or "CS1_6.7z")
    CS_DIR_NAME = str(_cs_config.get("dir_name", "CS1_6") or "CS1_6")
    CS_EXE_NAMES = tuple(
        str(name) for name in (_cs_config.get("exe_names")
                               or ["!!启动游戏.exe", "cs1.6.exe", "hl.exe"]))
    CS_STAMP_NAME = str(_cs_config.get("stamp_name", ".extracted")
                        or ".extracted")
    CS_RESOLVE_KW = {}
    if CS_VOLUME_PATTERN:
        CS_RESOLVE_KW["pattern"] = CS_VOLUME_PATTERN
    if CS_COOKIES:
        CS_RESOLVE_KW["cookies"] = CS_COOKIES
    TARGET_PROCESSES = [str(name) for name in _config["processes"]["targets"]]
    DATA_DIR = (str(_config["paths"]["data_dir"])
                or os.path.join(BASE_DIR, "data"))
except (OSError, ValueError, KeyError, TypeError, AttributeError) as _config_error:
    _error_text = (f"无法读取配置文件：{CONFIG_PATH}\n{_config_error}\n\n"
                   "请确认 config.toml 与程序在同一目录，且内容格式正确。")
    try:
        messagebox.showerror("LANChat 配置错误", _error_text)
    except Exception:
        print(_error_text)
    raise SystemExit(1)

HISTORY_DIR = os.path.join(DATA_DIR, "history")
os.makedirs(HISTORY_DIR, exist_ok=True)


# ============================== 界面层 ==============================
class ChatApp:
    def __init__(self, root, nick, downloader):
        self.root = root
        self.q = queue.Queue()
        self.downloader = downloader
        self.store = HistoryStore(HISTORY_DIR, MAX_HISTORY, self.q)
        self.node = ChatNode(
            nick, self.q,
            discovery_port=DISCOVERY_PORT,
            heartbeat_interval=HEARTBEAT_INTERVAL,
            peer_timeout=PEER_TIMEOUT,
            magic=APP_MAGIC,
        )
        self.current_conv = GROUP_CONV
        self.pending = {}
        self.peers = {}

        self._pending_flash = {}
        self._flash_running = False
        self._conv_labels = {}
        self._topmost_after_id = None

        self._notifications = []
        self._notif_seq = 0
        self._notif_panel_open = False
        self._toasts = []
        self._cs_status_key = None
        self._cs_last_state = "idle"
        self._closing = False

        self._build_ui()
        self._init_cs_status()
        self.node.start()
        self.store.load_async(GROUP_CONV)
        self.root.title(f"局域网聊天 — {self.node.nick}")
        self.root.after(80, self._poll_events)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(12000, self._check_discovery_hint)
        self.root.after(200, self._watch_focus_for_topmost)
        self.root.after(150, self._poll_cs_status)

    # ============================ UI 构建 ============================
    def _build_ui(self):
        win_w, win_h, min_w, min_h = fit_window_size(
            self.root, 1080, 680, 860, 540)
        self.root.geometry(f"{win_w}x{win_h}")
        self.root.configure(bg="#f5f5f5")
        self.root.minsize(min_w, min_h)

        # ---------- 左侧 ----------
        left = tk.Frame(self.root, width=px(230), bg="#ededed")
        left.pack(side="left", fill="y")
        left.pack_propagate(False)

        top = tk.Frame(left, bg="#dfdfdf")
        top.pack(fill="x")
        self.my_label = tk.Label(top, text=f"我：{self.node.nick}", anchor="w",
                                 font=(FONT, 11, "bold"), bg="#dfdfdf",
                                 fg="#333", padx=px(12), pady=px(10))
        self.my_label.pack(fill="x")

        # ---------- 工具箱（新增） ----------
        toolbox = tk.Frame(left, bg="#ededed")
        toolbox.pack(fill="x", padx=px(8), pady=(px(8), px(4)))

        tk.Label(toolbox, text="工具箱", anchor="w", font=(FONT, 9, "bold"),
                 bg="#ededed", fg="#666").pack(fill="x", pady=(0, px(4)))

        self.cs_btn = tk.Button(toolbox, text="启动 CS", command=self._launch_cs,
                                font=(FONT, 10, "bold"), bg="#4a90e2", fg="white",
                                activebackground="#3a7ac9", activeforeground="white",
                                relief="flat", cursor="hand2", pady=px(5))
        self.cs_btn.pack(fill="x", pady=px(2))

        self.cs_path_label = tk.Label(toolbox, text=self._cs_path_hint(), anchor="w",
                                      font=(FONT, 8), bg="#ededed", fg="#888",
                                      wraplength=px(214), justify="left")
        self.cs_path_label.pack(fill="x", pady=(0, px(4)))

        self.cs_download_btn = tk.Button(
            toolbox, text="取消下载", command=self._cancel_cs_download,
            font=(FONT, 9), bg="#e5e5e5", fg="#333",
            activebackground="#d5d5d5", relief="flat", cursor="hand2", pady=px(2))

        self.kill_btn = tk.Button(toolbox, text="关闭极域", command=self._kill_studentmain,
                                  font=(FONT, 10, "bold"), bg="#e94b3c", fg="white",
                                  activebackground="#c93a2c", activeforeground="white",
                                  relief="flat", cursor="hand2", pady=px(5))
        self.kill_btn.pack(fill="x", pady=px(2))

        self.list_sep = tk.Frame(left, height=px(1), bg="#d5d5d5")
        self.list_sep.pack(fill="x", padx=px(8), pady=(px(6), px(4)))

        # ---------- 会话/局域网用户列表（占满左侧剩余空间） ----------
        wrap = tk.Frame(left, bg="#ededed")
        wrap.pack(fill="both", expand=True)
        self.canvas = tk.Canvas(wrap, bg="#ededed", highlightthickness=0)
        vsb = tk.Scrollbar(wrap, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.list_frame = tk.Frame(self.canvas, bg="#ededed")
        self.canvas.create_window((0, 0), window=self.list_frame, anchor="nw", tags="inner")
        self.list_frame.bind("<Configure>",
                             lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>",
                         lambda e: self.canvas.itemconfig("inner", width=e.width))

        # ---------- 右侧 ----------
        right = tk.Frame(self.root, bg="#f7f7f7")
        right.pack(side="left", fill="both", expand=True)

        header = tk.Frame(right, bg="#ffffff")
        header.pack(side="top", fill="x")

        self.title_label = tk.Label(header, text="群聊（所有人）", anchor="w",
                                    font=(FONT, 12, "bold"), bg="#ffffff",
                                    fg="#222", padx=px(16), pady=px(10))
        self.title_label.pack(side="left", fill="x", expand=True)

        self.notify_btn = tk.Button(
            header, text="🔔 通知", command=self._toggle_notifications,
            font=(FONT, 9), bg="#ffffff", fg="#555555",
            activebackground="#f0f0f0", activeforeground="#333333",
            relief="flat", cursor="hand2", padx=px(10), pady=px(4), bd=0)
        self.notify_btn.pack(side="right", padx=(0, px(12)), pady=px(4))

        self.bottom = tk.Frame(right, bg="#ffffff", height=px(88))
        self.bottom.pack(side="bottom", fill="x")
        self.bottom.pack_propagate(False)

        self.send_btn = tk.Button(self.bottom, text="发送", command=self.send_current,
                                  font=(FONT, 11), bg="#07c160", fg="white",
                                  activebackground="#06a94f", relief="flat",
                                  width=8, cursor="hand2")
        self.send_btn.pack(side="right", padx=(0, px(12)), pady=px(8))

        self.input_box = tk.Text(self.bottom, height=2, font=(FONT, 11),
                                 relief="flat", bg="#ffffff", fg="#000000",
                                 padx=px(10), pady=px(8), wrap="word",
                                 insertbackground="black")
        self.input_box.pack(side="left", fill="both", expand=True,
                            padx=(px(10), px(6)), pady=px(8))
        self.input_box.bind("<Return>", self._on_enter)
        self.input_box.bind("<Shift-Return>", self._on_shift_enter)

        self.chat_area = scrolledtext.ScrolledText(
            right, state="disabled", wrap="word", font=(FONT, 11),
            bg="#f7f7f7", relief="flat", padx=px(16), pady=px(10),
            spacing1=px(2), spacing3=px(3), height=6)
        self.chat_area.pack(side="top", fill="both", expand=True)
        self.chat_area.tag_configure("meta", foreground="#8a8a8a", font=(FONT, 9))
        self.chat_area.tag_configure("me", foreground="#1a7f37", font=(FONT, 11))
        self.chat_area.tag_configure("peer", foreground="#1f4e9c", font=(FONT, 11))
        self.chat_area.tag_configure("sys", foreground="#b45309", font=(FONT, 9))

        self.toast_container = tk.Frame(right, bg="#f7f7f7")
        self.toast_container.place(relx=1.0, x=-px(14), y=px(58), anchor="ne")
        self._build_notification_panel(right)
        self._update_notify_btn()
        self.root.bind("<Button-1>", self._maybe_close_notifications, add="+")

        self._refresh_user_list()
        self.root.after(200, lambda: self.input_box.focus_set())

    # ============================ 工具箱功能 ============================
    def _cs_path_hint(self):
        p = self.downloader.exe_path()
        if p:
            return "内置 CS1.6：" + os.path.basename(p)
        st = self.downloader.get_status()
        state = st.get("state")
        if st.get("active") or state in CSDownloader.ACTIVE_STATES:
            if state == "downloading":
                return ("内置 CS1.6 下载中" + self._volume_suffix(st) + "："
                        + self._format_progress(st))
            if state == "extracting":
                return "内置 CS1.6 正在解压…"
            return "内置 CS1.6 正在获取下载链接…"
        if state == "failed":
            return "内置 CS1.6 下载失败（可点击「重试下载」）"
        if state == "cancelled":
            return "内置 CS1.6 下载已取消（可点击「重试下载」）"
        return "内置 CS1.6 未下载"

    @staticmethod
    def _volume_suffix(st):
        volumes = int(st.get("volumes") or 0)
        return f"（共 {volumes} 卷）" if volumes > 1 else ""

    @staticmethod
    def _format_progress(st):
        done = st.get("done") or 0
        total = st.get("total") or 0
        if total:
            percent = st.get("percent")
            if percent is None:
                percent = min(100.0, done * 100.0 / total)
            return (f"{percent:.0f}%（{done / (1 << 20):.1f}/"
                    f"{total / (1 << 20):.1f} MB）")
        if done:
            return f"已下载 {done / (1 << 20):.1f} MB"
        return "正在连接…"

    @staticmethod
    def _short_error(text, limit=180):
        text = " ".join(str(text or "未知错误").split())
        return text if len(text) <= limit else text[:limit - 1] + "…"

    def _describe_download_hint(self, st):
        state = st.get("state")
        if state == "downloading":
            return ("⏳ 内置 CS1.6 下载中" + self._volume_suffix(st) + "："
                    + self._format_progress(st))
        if state == "resolving" or (st.get("active") and state == "idle"):
            return "⏳ 内置 CS1.6：正在获取下载链接…"
        if state == "extracting":
            return "⏳ 内置 CS1.6：下载完成，正在解压…"
        if state == "failed":
            return "⚠ 内置 CS1.6 下载失败：" + self._short_error(st.get("error"))
        if state == "cancelled":
            return "⚠ 内置 CS1.6 下载已取消"
        return ""

    def _init_cs_status(self):
        st = self.downloader.get_status()
        if st.get("state") == "idle":
            self.downloader.start()
            st = self.downloader.get_status()
        self._cs_last_state = st.get("state")
        self._apply_cs_status(st, initial=True)

    def _poll_cs_status(self):
        if self._closing:
            return
        try:
            st = self.downloader.get_status()
            self._apply_cs_status(st)
        except tk.TclError:
            return
        if not self._closing:
            try:
                self.root.after(150, self._poll_cs_status)
            except tk.TclError:
                pass

    def _apply_cs_status(self, st, initial=False):
        state = st.get("state")
        key = (state, st.get("active"), st.get("done") // 4096,
               st.get("total") // 4096, st.get("percent"), st.get("error"),
               st.get("volumes"))
        if key == self._cs_status_key and not initial:
            return
        prev_state = self._cs_last_state
        self._cs_status_key = key
        self._cs_last_state = state

        try:
            self.cs_path_label.configure(text=self._cs_path_hint())
            active = bool(st.get("active") or state in CSDownloader.ACTIVE_STATES)
            btn = self.cs_download_btn
            if active:
                btn.configure(text="取消下载", command=self._cancel_cs_download)
                if not btn.winfo_manager():
                    btn.pack(fill="x", pady=(0, px(4)), before=self.kill_btn)
            elif state in ("failed", "cancelled"):
                btn.configure(text="重试下载", command=self._retry_cs_download)
                if not btn.winfo_manager():
                    btn.pack(fill="x", pady=(0, px(4)), before=self.kill_btn)
            elif btn.winfo_manager():
                btn.pack_forget()
        except (tk.TclError, AttributeError):
            pass

        if initial:
            if state == "failed":
                self._show_notice(self._describe_download_hint(st))
        elif state != prev_state:
            if state == "done":
                self._show_notice("✅ 内置 CS1.6 下载完成，可以启动了")
            elif state == "extracting":
                self._show_notice("⏳ 内置 CS1.6：下载完成，正在解压…")
            elif state in ("failed", "cancelled"):
                self._show_notice(self._describe_download_hint(st))

    def _cancel_cs_download(self):
        if self.downloader.is_active():
            self.downloader.cancel()

    def _retry_cs_download(self):
        if self.downloader.is_active():
            return
        self.downloader.start()
        self._show_notice("⏳ 已重新开始后台下载内置 CS1.6…")

    def _launch_cs(self):
        if sys.platform != "win32":
            messagebox.showinfo("提示", "该功能仅支持 Windows", parent=self.root)
            return
        path = self.downloader.exe_path()
        if not path:
            st = self.downloader.get_status()
            state = st.get("state")
            if st.get("active") or state in CSDownloader.ACTIVE_STATES:
                detail = self._format_progress(st) if state == "downloading" \
                    else ("正在解压" if state == "extracting" else "正在获取下载链接")
                messagebox.showinfo(
                    "请稍候",
                    f"内置 CS1.6 正在后台处理中（{detail}），完成后即可启动。",
                    parent=self.root)
                return
            if state == "failed":
                messagebox.showerror(
                    "启动 CS 失败",
                    "内置 CS1.6 下载失败：\n" + self._short_error(st.get("error"), 500),
                    parent=self.root)
                return
            self._retry_cs_download()
            return
        try:
            exe_name = os.path.basename(path).lower()
            if exe_name == "hl.exe":
                args = [path, "-game", "cstrike"]
            else:
                args = [path]
            subprocess.Popen(args, cwd=os.path.dirname(path))
            self._show_notice(f"CS 已启动：{os.path.basename(path)}")
        except Exception as e:
            messagebox.showerror("启动 CS 失败", str(e), parent=self.root)

    def _kill_studentmain(self):
        if sys.platform != "win32":
            messagebox.showinfo("提示", "该功能仅支持 Windows", parent=self.root)
            return
        killed = []
        not_found = []
        failed = []
        for exe in TARGET_PROCESSES:
            try:
                r = subprocess.run(
                    ["taskkill", "/F", "/IM", exe],
                    capture_output=True, timeout=10,
                    creationflags=_CREATE_NO_WINDOW)
                if r.returncode == 0:
                    killed.append(exe)
                elif r.returncode == 128:
                    not_found.append(exe)
                else:
                    failed.append(exe)
            except Exception:
                failed.append(exe)
        if killed:
            self._show_notice(f"✅ 已关闭：{', '.join(killed)}")
        elif not_found and not failed:
            self._show_notice("极域未在运行（或已被关闭）")
        else:
            msg = ("无法关闭以下进程，可能权限不足：\n  " + ", ".join(failed) +
                   "\n\n建议：\n"
                   "1. 右键本程序 → 以管理员身份运行\n"
                   "2. 或按 Ctrl+Shift+Esc 打开任务管理器手动结束 StudentMain.exe")
            self._show_notice("⚠ 关闭极域失败，可能需要管理员权限")
            messagebox.showwarning("关闭极域失败", msg, parent=self.root)

    # ============================ 会话列表 ============================
    def _refresh_user_list(self):
        for w in self.list_frame.winfo_children():
            w.destroy()
        self._conv_labels = {}

        self._add_item(GROUP_CONV, "群聊（所有人）", "👥", online=True)
        tk.Frame(self.list_frame, height=px(1), bg="#d5d5d5").pack(
            fill="x", padx=px(10), pady=px(4))

        online_peers = sorted([p for p in self.peers.values() if p.get("online")],
                              key=lambda p: p["nick"])
        offline_peers = sorted([p for p in self.peers.values() if not p.get("online")],
                               key=lambda p: p["nick"])

        if not online_peers and not offline_peers:
            tk.Label(self.list_frame, text="（暂无其他用户）", anchor="w",
                     font=(FONT, 9), bg="#ededed", fg="#999",
                     padx=px(12), pady=px(8)).pack(fill="x")
            return

        for p in online_peers:
            self._add_item(p["nick"], p["nick"], "●", online=True)

        if offline_peers:
            if online_peers:
                tk.Frame(self.list_frame, height=px(1), bg="#d5d5d5").pack(
                    fill="x", padx=px(10), pady=px(3))
            for p in offline_peers:
                self._add_item(p["nick"], p["nick"], "○", online=False)

    def _add_item(self, conv_id, text, prefix, online=True):
        active = (conv_id == self.current_conv)
        bg = "#d3e6ff" if active else "#ededed"
        fg = "#222" if online else "#999"
        label_text = f"{prefix} {text}"
        if not online and conv_id != GROUP_CONV:
            label_text += "（离线）"
        lbl = tk.Label(self.list_frame, text=label_text, anchor="w",
                       bg=bg, fg=fg, font=(FONT, 11),
                       padx=px(12), pady=px(9), cursor="hand2")
        lbl.pack(fill="x", padx=px(4), pady=px(1))
        self._conv_labels[conv_id] = lbl
        setattr(lbl, "_is_online", online)
        lbl.bind("<Button-1>", lambda e, c=conv_id: self.open_conversation(c))
        if online:
            lbl.bind("<Enter>", lambda e, l=lbl, c=conv_id:
                     l.configure(bg="#e2e2e2") if c != self.current_conv else None)
            lbl.bind("<Leave>", lambda e, l=lbl, c=conv_id:
                     l.configure(bg="#d3e6ff" if c == self.current_conv else "#ededed"))

    def open_conversation(self, conv_id):
        if conv_id in self._pending_flash:
            self._pending_flash.pop(conv_id, None)
            self._apply_flash_color(conv_id, on=False)

        self.current_conv = conv_id
        if conv_id == GROUP_CONV:
            self.title_label.configure(text="群聊（所有人）")
        else:
            peer = None
            for p in self.peers.values():
                if p["nick"] == conv_id:
                    peer = p
                    break
            if peer is None:
                self.title_label.configure(text=conv_id + "（离线）")
            elif peer.get("online"):
                self.title_label.configure(text=conv_id)
            else:
                self.title_label.configure(text=conv_id + "（离线）")
        self._refresh_user_list()
        self._render_all()
        self.store.load_async(conv_id)
        self.input_box.focus_set()

    # ============================ 历史记录 ============================
    def add_message(self, conv_id, rec):
        was_loaded = self.store.append(conv_id, rec)
        if conv_id == self.current_conv and was_loaded:
            self._render_rec(rec)
            self.chat_area.see("end")

    # ============================ 渲染 ============================
    def _append_text(self, text, *tags):
        self.chat_area.configure(state="normal")
        self.chat_area.insert("end", text, tags if tags else ())
        self.chat_area.configure(state="disabled")

    def _render_rec(self, rec):
        direction = rec.get("direction")
        if direction == "sys":
            self._append_text("      " + rec.get("text", "") + "\n\n", "sys")
            return
        ts = rec.get("ts") or time.time()
        tstr = time.strftime("%H:%M:%S", time.localtime(ts))
        tag = "me" if direction == "out" else "peer"
        self._append_text(f"{rec.get('nick', '')}   {tstr}\n", "meta")
        self._append_text(rec.get("text", "") + "\n", tag)
        mid = rec.get("mid")
        if mid and direction == "out":
            self._append_text(rec.get("status", "") + "\n", f"st_{mid}", "meta")
        self._append_text("\n")

    def _render_all(self):
        self.chat_area.configure(state="normal")
        self.chat_area.delete("1.0", "end")
        self.chat_area.configure(state="disabled")
        for rec in self.store.records(self.current_conv):
            self._render_rec(rec)
        self.chat_area.see("end")

    def _set_status(self, mid, status_text, conv_id):
        self.store.update_status(conv_id, mid, status_text)
        if conv_id != self.current_conv:
            return
        r = self.chat_area.tag_ranges(f"st_{mid}")
        if not r:
            return
        self.chat_area.configure(state="normal")
        self.chat_area.delete(r[0], r[1])
        self.chat_area.insert(r[0], status_text, (f"st_{mid}", "meta"))
        self.chat_area.configure(state="disabled")

    # ============================ 发送 ============================
    def _on_enter(self, event):
        self.send_current()
        return "break"

    def _on_shift_enter(self, event):
        self.input_box.insert("insert", "\n")
        return "break"

    def _uid_for_nick(self, nick):
        for uid, p in self.peers.items():
            if p["nick"] == nick:
                return uid
        return None

    def send_current(self):
        text = self.input_box.get("1.0", "end").strip()
        if not text:
            return
        self.input_box.delete("1.0", "end")
        conv = self.current_conv

        if conv == GROUP_CONV:
            self.node.send_group(text)
            self.add_message(conv, {"nick": "我", "text": text, "direction": "out",
                                    "ts": time.time(), "status": ""})
            return

        uid = self._uid_for_nick(conv)
        if not uid:
            self.add_message(conv, {"nick": "系统", "text": "对方不在线，消息未发送",
                                    "direction": "sys", "ts": time.time()})
            return

        peer = self.peers.get(uid)
        if not peer or not peer.get("online"):
            self.add_message(conv, {"nick": "系统", "text": "对方已离线，消息未发送",
                                    "direction": "sys", "ts": time.time()})
            return

        mid = uuid.uuid4().hex
        rec = {"nick": "我", "text": text, "direction": "out",
               "ts": time.time(), "mid": mid, "status": "⏳ 发送中"}
        self.pending[mid] = conv
        self.add_message(conv, rec)
        self.node.send_private_async(uid, text, mid)

    # ============================ 事件轮询 ============================
    def _poll_events(self):
        if self._closing:
            return
        try:
            while True:
                ev, payload = self.q.get_nowait()
                if ev == "peers":
                    self._on_peers(payload)
                elif ev == "private":
                    self._on_private(payload)
                elif ev == "group":
                    self._on_group(payload)
                elif ev == "ack":
                    self._on_ack(payload)
                elif ev == "send_result":
                    self._on_send_result(payload)
                elif ev == "history":
                    if payload == self.current_conv:
                        self._render_all()
                elif ev == "self_nick":
                    self.my_label.configure(text=f"我：{payload}")
                    self.root.title(f"局域网聊天 — {payload}")
                elif ev == "notice":
                    self._show_notice(payload)
        except queue.Empty:
            pass
        if not self._closing:
            try:
                self.root.after(80, self._poll_events)
            except tk.TclError:
                pass

    def _on_peers(self, snapshot):
        self.peers = snapshot
        self._refresh_user_list()
        if self.current_conv != GROUP_CONV:
            peer = None
            for p in snapshot.values():
                if p["nick"] == self.current_conv:
                    peer = p
                    break
            if peer is None:
                self.title_label.configure(text=self.current_conv + "（离线）")
            elif peer.get("online"):
                self.title_label.configure(text=self.current_conv)
            else:
                self.title_label.configure(text=self.current_conv + "（离线）")

    def _on_private(self, msg):
        nick = str(msg.get("from_nick") or "未知")[:32]
        rec = {"nick": nick, "text": msg.get("content", ""),
               "direction": "in", "ts": msg.get("timestamp", time.time())}
        self.add_message(nick, rec)

        active = self._is_window_active()
        is_current = (nick == self.current_conv)

        if is_current:
            if not active:
                self._bring_to_front()
        else:
            self._show_notice(f"收到来自「{nick}」的新消息")
            if not active:
                self._bring_to_front()
                self.open_conversation(nick)
            else:
                self._flash_conv(nick)

    def _on_group(self, msg):
        nick = str(msg.get("from_nick") or "未知")[:32]
        rec = {"nick": nick, "text": msg.get("content", ""),
               "direction": "in", "ts": msg.get("timestamp", time.time())}
        self.add_message(GROUP_CONV, rec)

        active = self._is_window_active()
        is_current = (self.current_conv == GROUP_CONV)

        if is_current:
            if not active:
                self._bring_to_front()
        else:
            self._show_notice(f"群聊有新消息（来自「{nick}」）")
            if not active:
                self._bring_to_front()
                self.open_conversation(GROUP_CONV)
            else:
                self._flash_conv(GROUP_CONV)

    def _on_ack(self, msg):
        mid = msg.get("messageId")
        conv = self.pending.pop(mid, None)
        if not conv:
            return
        self._set_status(mid, "✓ 已送达", conv)

    def _on_send_result(self, result):
        mid = result.get("messageId")
        conv = self.pending.pop(mid, None)
        if not conv:
            return
        if result.get("ok"):
            return
        self._set_status(mid, "✗ " + (result.get("error") or "发送失败"), conv)

    # ============================ 通知中心 / Toast ============================
    def _build_notification_panel(self, parent):
        self.notif_panel = tk.Frame(parent, bg="#ffffff",
                                    highlightbackground="#d0d0d0",
                                    highlightthickness=px(1))
        top = tk.Frame(self.notif_panel, bg="#ffffff")
        top.pack(fill="x")
        tk.Label(top, text="通知中心", anchor="w", font=(FONT, 10, "bold"),
                 bg="#ffffff", fg="#333333", padx=px(10), pady=px(6)).pack(side="left")
        tk.Button(top, text="全部清除", command=self._clear_notifications,
                  font=(FONT, 8), bg="#f2f2f2", fg="#555555",
                  activebackground="#e5e5e5", activeforeground="#333333",
                  relief="flat", cursor="hand2", padx=px(8), pady=px(2),
                  bd=0).pack(side="right", padx=px(8), pady=px(4))
        tk.Frame(self.notif_panel, height=px(1), bg="#e2e2e2").pack(fill="x")

        body = tk.Frame(self.notif_panel, bg="#ffffff")
        body.pack(fill="both", expand=True)
        self.notif_canvas = tk.Canvas(body, bg="#ffffff", highlightthickness=0,
                                      width=px(320), height=px(44))
        self.notif_scroll = tk.Scrollbar(body, orient="vertical",
                                         command=self.notif_canvas.yview)
        self.notif_canvas.configure(yscrollcommand=self.notif_scroll.set)
        self.notif_scroll.pack(side="right", fill="y")
        self.notif_canvas.pack(side="left", fill="both", expand=True)
        self._notif_inner = tk.Frame(self.notif_canvas, bg="#ffffff")
        self._notif_win = self.notif_canvas.create_window(
            (0, 0), window=self._notif_inner, anchor="nw")
        self.notif_canvas.bind(
            "<Configure>",
            lambda e: self.notif_canvas.itemconfig(self._notif_win,
                                                   width=e.width))

    def _show_notice(self, text):
        """新增一条通知：右上角短暂弹出 Toast，同时保留在通知中心"""
        text = str(text or "").strip()
        if not text:
            return
        self._notif_seq += 1
        self._notifications.append({
            "id": self._notif_seq,
            "text": text,
            "ts": time.time(),
            "read": self._notif_panel_open,
        })
        if len(self._notifications) > MAX_NOTIFICATIONS:
            del self._notifications[:len(self._notifications)
                                     - MAX_NOTIFICATIONS]
        self._update_notify_btn()
        if self._notif_panel_open:
            self._render_notifications()
        else:
            self._show_toast(text)

    def _unread_count(self):
        return sum(1 for n in self._notifications if not n["read"])

    def _update_notify_btn(self):
        try:
            unread = self._unread_count()
            if unread:
                self.notify_btn.configure(text=f"🔔 通知 ({unread})",
                                          fg="#d35400")
            else:
                self.notify_btn.configure(text="🔔 通知", fg="#555555")
        except (tk.TclError, AttributeError):
            pass

    def _toggle_notifications(self):
        if self._notif_panel_open:
            self._close_notifications()
        else:
            self._open_notifications()

    def _open_notifications(self):
        self._notif_panel_open = True
        for n in self._notifications:
            n["read"] = True
        self._update_notify_btn()
        self._render_notifications()
        try:
            self.notif_panel.place(relx=1.0, x=-px(12), y=px(52), anchor="ne")
            self.notif_panel.lift()
        except tk.TclError:
            pass

    def _close_notifications(self):
        self._notif_panel_open = False
        try:
            self.notif_panel.place_forget()
        except tk.TclError:
            pass

    def _maybe_close_notifications(self, event):
        if not self._notif_panel_open:
            return
        widget = getattr(event, "widget", None)
        if widget is not None:
            for target in (self.notif_panel, self.notify_btn):
                if self._is_descendant(widget, target):
                    return
        self._close_notifications()

    @staticmethod
    def _is_descendant(widget, ancestor):
        w = widget
        while w is not None:
            if w is ancestor:
                return True
            w = getattr(w, "master", None)
        return False

    def _dismiss_notification(self, notif_id):
        self._notifications = [n for n in self._notifications
                               if n["id"] != notif_id]
        self._render_notifications()
        self._update_notify_btn()

    def _clear_notifications(self):
        self._notifications = []
        self._render_notifications()
        self._update_notify_btn()
        for frame, _text, _after in list(self._toasts):
            self._dismiss_toast(frame)

    def _render_notifications(self):
        try:
            for w in self._notif_inner.winfo_children():
                w.destroy()
            if not self._notifications:
                tk.Label(self._notif_inner, text="暂无通知", anchor="w",
                         font=(FONT, 9), bg="#ffffff", fg="#999999",
                         padx=px(12), pady=px(14)).pack(fill="x")
            else:
                for n in reversed(self._notifications):
                    self._build_notification_row(n)
            self._notif_inner.update_idletasks()
            self.root.update_idletasks()
            need = self._notif_inner.winfo_reqheight()
            self.notif_canvas.configure(
                height=min(max(need, px(44)), px(NOTIF_PANEL_MAX_H)),
                scrollregion=self.notif_canvas.bbox("all"))
            self.notif_canvas.yview_moveto(0.0)
            self._bind_notif_wheel(self._notif_inner)
        except (tk.TclError, AttributeError):
            pass

    def _build_notification_row(self, n):
        row = tk.Frame(self._notif_inner, bg="#ffffff")
        row.pack(fill="x")
        tstr = time.strftime("%H:%M:%S", time.localtime(n["ts"]))
        lbl = tk.Label(row, text=f"{tstr}\n{n['text']}", anchor="w",
                       justify="left", font=(FONT, 9), bg="#ffffff",
                       fg="#333333", wraplength=px(260), padx=px(10), pady=px(6))
        lbl.pack(side="left", fill="x", expand=True)
        tk.Button(row, text="×",
                  command=lambda i=n["id"]: self._dismiss_notification(i),
                  font=(FONT, 10, "bold"), bg="#ffffff", fg="#999999",
                  activebackground="#f2f2f2", activeforeground="#333333",
                  relief="flat", bd=0, cursor="hand2", width=2).pack(
            side="right", anchor="n", padx=(0, px(6)), pady=px(4))
        tk.Frame(self._notif_inner, height=px(1), bg="#ededed").pack(
            fill="x", padx=px(8))

    def _bind_notif_wheel(self, widget):
        try:
            widget.bind("<MouseWheel>", self._on_notif_wheel, add="+")
        except tk.TclError:
            return
        for child in widget.winfo_children():
            self._bind_notif_wheel(child)

    def _on_notif_wheel(self, event):
        try:
            delta = int(-event.delta / 120) or (-1 if event.delta > 0 else 1)
            self.notif_canvas.yview_scroll(delta, "units")
        except tk.TclError:
            pass
        return "break"

    def _show_toast(self, text):
        if self._notif_panel_open:
            return
        text = str(text or "").strip()
        if not text:
            return
        try:
            if not self.toast_container.winfo_exists():
                return
            for _frame, existing, _after in list(self._toasts):
                if existing == text:
                    return
            while len(self._toasts) >= MAX_TOASTS:
                self._dismiss_toast(self._toasts[0][0])
            frame = tk.Frame(self.toast_container, bg="#303030")
            lbl = tk.Label(frame, text=text, bg="#303030", fg="#ffffff",
                           font=(FONT, 9), justify="left", anchor="w",
                           wraplength=px(320), padx=px(12), pady=px(8))
            lbl.pack(fill="x")
            frame.pack(fill="x", pady=px(4))
            for w in (frame, lbl):
                w.bind("<Button-1>",
                       lambda e, f=frame: self._dismiss_toast(f))
            after_id = self.root.after(
                TOAST_MS, lambda f=frame: self._dismiss_toast(f))
            self._toasts.append((frame, text, after_id))
            self.toast_container.lift()
        except tk.TclError:
            pass

    def _dismiss_toast(self, frame):
        for i, (f, _text, after_id) in enumerate(list(self._toasts)):
            if f is frame:
                self._toasts.pop(i)
                try:
                    self.root.after_cancel(after_id)
                except tk.TclError:
                    pass
                try:
                    f.destroy()
                except tk.TclError:
                    pass
                return
        try:
            frame.destroy()
        except tk.TclError:
            pass

    def _check_discovery_hint(self):
        if not self.peers:
            self._show_notice("未发现其他用户。\n"
                              "请检查：\n"
                              "1. 是否与对方在同一局域网\n"
                              "2. Windows 防火墙是否允许本程序通信\n"
                              "3. 是否有多台机器在同一网段")

    # ============================ 焦点 / 置顶 / 闪烁 ============================
    def _get_hwnd(self):
        if sys.platform != "win32":
            return 0
        try:
            import ctypes
        except Exception:
            return 0
        for getter in (lambda: int(self.root.frame(), 16),
                       lambda: int(self.root.winfo_id())):
            try:
                h = getter()
                if h:
                    top = ctypes.windll.user32.GetAncestor(h, 2)
                    return top or h
            except Exception:
                continue
        return 0

    def _force_foreground(self):
        if sys.platform != "win32":
            try:
                self.root.deiconify()
                self.root.lift()
                self.root.focus_force()
                return True
            except Exception:
                return False

        import ctypes
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32

        hwnd = self._get_hwnd()
        if not hwnd:
            return False
        if user32.GetForegroundWindow() == hwnd:
            return True

        try:
            user32.ShowWindow(hwnd, 9)
        except Exception:
            pass

        fg_hwnd = user32.GetForegroundWindow()
        fg_thread = user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
        cur_thread = kernel32.GetCurrentThreadId()

        attached = False
        if fg_thread and fg_thread != cur_thread:
            try:
                attached = bool(user32.AttachThreadInput(cur_thread, fg_thread, True))
            except Exception:
                attached = False

        try:
            user32.SetForegroundWindow(hwnd)
            user32.BringWindowToTop(hwnd)
            try:
                self.root.focus_force()
            except Exception:
                pass
        finally:
            if attached:
                try:
                    user32.AttachThreadInput(cur_thread, fg_thread, False)
                except Exception:
                    pass

        return user32.GetForegroundWindow() == hwnd

    def _bring_to_front(self):
        if self._force_foreground():
            return
        try:
            self.root.deiconify()
            self.root.lift()
            self.root.attributes("-topmost", True)
            self.root.focus_force()
        except Exception:
            pass
        if self._topmost_after_id is not None:
            try:
                self.root.after_cancel(self._topmost_after_id)
            except Exception:
                pass
        self._topmost_after_id = self.root.after(3000, self._clear_topmost)

    def _clear_topmost(self):
        self._topmost_after_id = None
        try:
            self.root.attributes("-topmost", False)
        except Exception:
            pass

    def _watch_focus_for_topmost(self):
        if self._topmost_after_id is not None and not self._is_window_active():
            try:
                self.root.after_cancel(self._topmost_after_id)
            except Exception:
                pass
            self._topmost_after_id = None
            try:
                self.root.attributes("-topmost", False)
            except Exception:
                pass
        self.root.after(200, self._watch_focus_for_topmost)

    def _is_window_active(self):
        if sys.platform == "win32":
            try:
                import ctypes
                fg = ctypes.windll.user32.GetForegroundWindow()
                hwnd = self._get_hwnd()
                return hwnd != 0 and fg == hwnd
            except Exception:
                pass
        try:
            focused = self.root.focus_displayof()
            if focused is None:
                return False
            try:
                return focused.winfo_toplevel() is self.root
            except Exception:
                return False
        except Exception:
            return True

    def _flash_conv(self, conv_id):
        self._pending_flash[conv_id] = 8
        if not self._flash_running:
            self._flash_running = True
            self.root.after(0, self._flash_tick)

    def _flash_tick(self):
        to_remove = []
        for conv_id, remain in list(self._pending_flash.items()):
            if remain <= 0:
                to_remove.append(conv_id)
                self._apply_flash_color(conv_id, on=False)
                continue
            self._apply_flash_color(conv_id, on=(remain % 2 == 0))
            self._pending_flash[conv_id] = remain - 1
        for c in to_remove:
            del self._pending_flash[c]
        if self._pending_flash:
            self.root.after(250, self._flash_tick)
        else:
            self._flash_running = False

    def _apply_flash_color(self, conv_id, on):
        lbl = self._conv_labels.get(conv_id)
        if lbl is None:
            return
        try:
            if on:
                lbl.configure(bg="#ff9800", fg="#ffffff")
            else:
                if conv_id == self.current_conv:
                    lbl.configure(bg="#d3e6ff", fg="#222")
                else:
                    is_online = getattr(lbl, "_is_online", True)
                    lbl.configure(bg="#ededed", fg="#222" if is_online else "#999")
        except tk.TclError:
            pass

    def _on_close(self):
        self._closing = True
        try:
            if self.downloader.is_active():
                self.downloader.cancel()
            self.node.stop()
            self.store.close()
        finally:
            self.root.destroy()


# ============================== 启动入口 ==============================
def default_nick():
    try:
        h = socket.gethostname()
        return h[:12] if h else "同学" + uuid.uuid4().hex[:3]
    except Exception:
        return "同学" + uuid.uuid4().hex[:3]


def ask_nickname_in_root(root):
    for w in root.winfo_children():
        w.destroy()
    root.title("局域网聊天工具")
    win_w, win_h, _min_w, _min_h = fit_window_size(root, 400, 220, 400, 220)
    root.geometry(f"{win_w}x{win_h}")
    root.resizable(False, False)
    root.configure(bg="#f7f7f7")

    state: dict = {"nick": None}
    done_var = tk.BooleanVar(root, False)

    tk.Label(root, text="请输入你的昵称", font=(FONT, 13, "bold"),
             bg="#f7f7f7", fg="#222").pack(pady=(px(26), px(12)))

    var = tk.StringVar(value=default_nick())
    entry = tk.Entry(root, textvariable=var, font=(FONT, 12),
                     justify="center", relief="flat", bg="#ffffff")
    entry.pack(padx=px(40), fill="x", ipady=px(7))
    entry.focus_set()
    entry.select_range(0, "end")

    def submit(event=None):
        n = var.get().strip()
        if not n:
            messagebox.showwarning("提示", "昵称不能为空", parent=root)
            return
        state["nick"] = n[:16]
        done_var.set(True)

    tk.Button(root, text="进入聊天", command=submit, font=(FONT, 11),
              bg="#07c160", fg="white", relief="flat", width=14,
              cursor="hand2").pack(pady=px(18))
    root.bind("<Return>", submit)

    def on_close():
        state["nick"] = None
        done_var.set(True)
    root.protocol("WM_DELETE_WINDOW", on_close)

    root.update_idletasks()
    root.deiconify()
    root.lift()
    root.focus_force()

    try:
        root.wait_variable(done_var)
    except tk.TclError:
        pass
    root.unbind("<Return>")
    return state["nick"]


def main():
    global UI_SCALE
    if sys.platform == "win32":
        try:
            import ctypes
            try:
                ctypes.windll.shcore.SetProcessDpiAwareness(1)
            except Exception:
                ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

    try:
        root = tk.Tk()
    except Exception as e:
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, f"Tk 初始化失败：{e}", "LANChat", 0x10)
        except Exception:
            print(f"Tk 初始化失败：{e}")
        return

    UI_SCALE = detect_ui_scale(root)

    downloader = CSDownloader(
        BASE_DIR,
        archive_url=CS_ARCHIVE_URL,
        archive_name=CS_ARCHIVE_NAME,
        dir_name=CS_DIR_NAME,
        exe_names=CS_EXE_NAMES,
        stamp_name=CS_STAMP_NAME,
        magic=APP_MAGIC,
        share_url=CS_SHARE_URL,
        share_password=CS_SHARE_PASSWORD,
        resolve_kw=CS_RESOLVE_KW,
    )
    # 与昵称设置窗口同时进行：解析分享链接（仅在未配置直链时）、下载并解压
    downloader.start()

    try:
        nick = ask_nickname_in_root(root)
        if not nick:
            downloader.cancel()
            root.destroy()
            return

        for w in root.winfo_children():
            w.destroy()
        root.resizable(True, True)
        root.protocol("WM_DELETE_WINDOW", root.destroy)

        app = ChatApp(root, nick, downloader)
        root.deiconify()
        root.lift()
        root.mainloop()
    except Exception:
        downloader.cancel()
        import traceback
        tb = traceback.format_exc()
        try:
            messagebox.showerror("启动失败", tb[:1500])
        except Exception:
            print(tb)
        raise


if __name__ == "__main__":
    main()
