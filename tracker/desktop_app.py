from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes
import datetime
import json
import os
import queue
import shutil
import subprocess
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any
import webbrowser

import cv2
import numpy as np
from PIL import Image, ImageTk

from tracker.capture import list_monitors
from tracker.lan_utils import detect_lan_ipv4_candidates, render_qr_pil
from tracker.progress_store import ProgressValidationError
from tracker.roi_selector import select_minimap_roi
from tracker.server import NavEngineService

BG = "#0d111a"
CARD = "#151b28"
CARD_INNER = "#1c2436"
BORDER = "#3a3529"
GOLD = "#e6c67c"
GOLD_BRIGHT = "#f6dc96"
TEXT = "#eef1f7"
MUTED = "#9aa6be"
OK = "#5be09d"
WARN = "#f4b95a"
ERR = "#f06d6d"


def _enable_dpi_awareness() -> None:
    from tracker.capture import ensure_dpi_awareness

    ensure_dpi_awareness()


class DesktopController:
    """Testable non-GUI controller bridging NavEngineService and Tkinter widgets."""

    def __init__(self, service: Any) -> None:
        self.service = service

    @staticmethod
    def format_pose_status(pose: dict[str, Any], lock_confirmed: bool = False) -> str:
        st = str(pose.get("state", "idle"))
        x = float(pose.get("x", 0.0))
        y = float(pose.get("y", 0.0))
        if st == "tracking":
            return f"定位追踪中 ({x:.0f}, {y:.0f})"
        if st == "locking":
            if lock_confirmed:
                return "大地图已锁点 · 关闭大地图开始追踪"
            return "正在识别大地图锁点..."
        if st == "paused":
            return "已暂停追踪"
        if st == "lost":
            return "暂时丢锁 · 游戏内按 M 重锁"
        if st == "loading":
            return "正在启动视觉引擎..."
        return "等待游戏内按 M 打开大地图锁点"

    @staticmethod
    def status_color(state: str) -> str:
        if state == "tracking":
            return OK
        if state in ("locking", "idle", "loading"):
            return WARN
        return ERR

    def export_progress_file(self, dest_path: Path) -> str:
        all_ids, _ = self.service.asset_manager.get_marker_sets()
        payload = self.service.progress_store.export_gucia_json(
            all_known_ids=all_ids if all_ids else None
        )
        dest_path = Path(dest_path)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest_path.with_name(dest_path.name + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(dest_path)
        true_count = sum(1 for k, v in payload.items() if k not in ("__idScheme", "__notes") and v is True)
        return f"已导出 {true_count} 个已清点位（Gucia 互通格式）至 {dest_path.name}"

    def import_progress_file(self, src_path: Path, mode: str = "merge") -> str:
        raw = json.loads(Path(src_path).read_text(encoding="utf-8"))
        summary = self.service.progress_store.import_gucia_json(raw, mode=mode)
        self.service.notify_progress_changed()
        mode_cn = "合并导入" if mode == "merge" else "覆盖恢复"
        return f"{mode_cn}导入成功：文件含 {summary.imported_true} 项，当前总计 {summary.total_collected} 项已清"

    def clear_progress(self) -> str:
        self.service.progress_store.clear_all()
        self.service.notify_progress_changed()
        return "已清空全部收集进度"


def _render_minimap_preview_pil(mini_bgr: np.ndarray | None, size: int = 160) -> Image.Image:
    if mini_bgr is None or mini_bgr.size == 0:
        img = Image.new("RGB", (size, size), (16, 21, 33))
        return img
    h, w = mini_bgr.shape[:2]
    interp = cv2.INTER_AREA if max(h, w) > size else cv2.INTER_LINEAR
    vis = cv2.resize(mini_bgr, (size, size), interpolation=interp)
    c = size // 2
    r = size // 2
    ring_thick = 2 if size >= 200 else 1
    cv2.circle(vis, (c, c), int(round(r * 0.78)), (80, 210, 255), ring_thick, cv2.LINE_AA)
    cv2.circle(vis, (c, c), int(round(r * 0.22)), (80, 210, 255), ring_thick, cv2.LINE_AA)
    tick = max(4, size // 36)
    cv2.line(vis, (c - tick, c), (c + tick, c), (140, 225, 255), 1, cv2.LINE_AA)
    cv2.line(vis, (c, c - tick), (c, c + tick), (140, 225, 255), 1, cv2.LINE_AA)
    rgb = cv2.cvtColor(vis, cv2.COLOR_BGR2RGB)
    return Image.fromarray(rgb)


class SilverPalaceDesktopApp:
    """Unified dark-gold native Windows desktop control center for Silver Palace Navigator."""

    def __init__(
        self,
        service: Any | None = None,
        config_path: Path = Path("config.json"),
        data_dir: Path = Path("data"),
        auto_poll: bool = True,
    ) -> None:
        _enable_dpi_awareness()
        self.service = service or NavEngineService(config_path=config_path, data_dir=data_dir)
        self.controller = DesktopController(self.service)
        self._auto_poll = auto_poll
        self._closed = False
        self._poll_job: str | None = None
        self._ui_queue: queue.Queue[Any] = queue.Queue()
        self._qr_photo: ImageTk.PhotoImage | None = None
        self._mini_photo: ImageTk.PhotoImage | None = None
        self._last_qr_url: str = ""
        self._monitors = self._safe_list_monitors()
        self._lan_ips = detect_lan_ipv4_candidates() or ["127.0.0.1"]

        self.root = tk.Tk()
        self.root.title("白银之城 · 一体化副屏导航软件")
        # 根据实际窗口 DPI 计算物理像素缩放倍率，避免 4K 175% 等高缩放下字体放大但窗体仍偏小
        try:
            dpi = float(self.root.winfo_fpixels("1i"))
        except Exception:
            dpi = 96.0
        self._ui_scale = max(1.0, min(3.0, dpi / 96.0))
        scr_w = max(800, int(self.root.winfo_screenwidth()))
        scr_h = max(600, int(self.root.winfo_screenheight()))
        init_w = min(self._s(900), max(720, scr_w - 40))
        init_h = min(self._s(680), max(540, scr_h - 80))
        min_w = min(self._s(780), init_w)
        min_h = min(self._s(580), init_h)
        self.root.geometry(f"{init_w}x{init_h}")
        self.root.minsize(min_w, min_h)
        self.root.configure(bg=BG)
        self.root.protocol("WM_DELETE_WINDOW", self.close)

        self._configure_ttk_styles()
        self._build_ui()
        self._start_service()

        if self._auto_poll:
            self._schedule_poll()

    def _s(self, px: int) -> int:
        """将 96 DPI 基准像素按当前界面 DPI 倍率换算为物理像素。"""
        return max(1, int(round(px * getattr(self, "_ui_scale", 1.0))))

    @staticmethod
    def _safe_list_monitors() -> list[dict[str, int]]:
        try:
            mons = list_monitors()
            return mons if mons else [{"index": 1, "width": 1920, "height": 1080}]
        except Exception:
            return [{"index": 1, "width": 1920, "height": 1080}]

    def _configure_ttk_styles(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure(
            "Dark.TCombobox",
            fieldbackground=CARD_INNER,
            background=CARD_INNER,
            foreground=TEXT,
            arrowcolor=GOLD,
            bordercolor=BORDER,
        )

    def _make_btn(
        self,
        parent: tk.Misc,
        text: str,
        command: Any,
        gold: bool = False,
        danger: bool = False,
        width: int | None = None,
    ) -> tk.Button:
        bg = GOLD if gold else ("#3a1f24" if danger else CARD_INNER)
        fg = "#16120a" if gold else ("#ffb4b4" if danger else TEXT)
        active_bg = GOLD_BRIGHT if gold else ("#522930" if danger else "#27334d")
        kw: dict[str, Any] = {
            "text": text,
            "command": command,
            "bg": bg,
            "fg": fg,
            "activebackground": active_bg,
            "activeforeground": fg,
            "relief": tk.FLAT,
            "bd": 0,
            "padx": 12,
            "pady": 7,
            "cursor": "hand2",
            "font": ("Microsoft YaHei UI", 9, "bold" if gold else "normal"),
        }
        if width is not None:
            kw["width"] = width
        return tk.Button(parent, **kw)

    def _build_ui(self) -> None:
        # Top status bar
        top = tk.Frame(self.root, bg=CARD, highlightbackground=BORDER, highlightthickness=1)
        top.pack(fill=tk.X, padx=14, pady=(12, 8))

        left_st = tk.Frame(top, bg=CARD)
        left_st.pack(side=tk.LEFT, padx=12, pady=10)

        dot_sz = self._s(12)
        self.dot_canvas = tk.Canvas(left_st, width=dot_sz, height=dot_sz, bg=CARD, highlightthickness=0)
        self.dot_canvas.pack(side=tk.LEFT, padx=(0, self._s(8)))
        self._dot_id = self.dot_canvas.create_oval(
            self._s(2), self._s(2), self._s(11), self._s(11), fill=WARN, outline=""
        )

        self.lbl_status = tk.Label(
            left_st, text="正在启动导航引擎...", bg=CARD, fg=TEXT, font=("Microsoft YaHei UI", 10, "bold")
        )
        self.lbl_status.pack(side=tk.LEFT)

        self.lbl_backend = tk.Label(
            left_st, text="", bg=CARD, fg=MUTED, font=("Microsoft YaHei UI", 9)
        )
        self.lbl_backend.pack(side=tk.LEFT, padx=(10, 0))

        right_act = tk.Frame(top, bg=CARD)
        right_act.pack(side=tk.RIGHT, padx=10, pady=8)

        self.btn_relock = self._make_btn(right_act, "重锁大地图", self._on_relock)
        self.btn_relock.pack(side=tk.LEFT, padx=3)
        self.btn_pause = self._make_btn(right_act, "暂停/继续", self._on_toggle_pause)
        self.btn_pause.pack(side=tk.LEFT, padx=3)
        self.btn_roi = self._make_btn(right_act, "框选小地图", self._on_select_roi)
        self.btn_roi.pack(side=tk.LEFT, padx=3)

        mon_labels = [f"主屏 #{m['index']} ({m['width']}×{m['height']})" for m in self._monitors]
        self.var_monitor = tk.StringVar(value=mon_labels[0])
        for idx, m in enumerate(self._monitors):
            if m["index"] == getattr(self.service.cfg, "monitor_index", 1):
                self.var_monitor.set(mon_labels[idx])
                break
        self.cmb_monitor = ttk.Combobox(
            right_act,
            textvariable=self.var_monitor,
            values=mon_labels,
            state="readonly",
            width=18,
            style="Dark.TCombobox",
        )
        self.cmb_monitor.pack(side=tk.LEFT, padx=(6, 0))
        self.cmb_monitor.bind("<<ComboboxSelected>>", self._on_switch_monitor)

        # Two-column main content
        grid = tk.Frame(self.root, bg=BG)
        grid.pack(fill=tk.BOTH, expand=True, padx=14, pady=4)
        grid.columnconfigure(0, weight=1, uniform="col")
        grid.columnconfigure(1, weight=1, uniform="col")
        grid.rowconfigure(0, weight=1)

        left_col = tk.Frame(grid, bg=BG)
        left_col.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        right_col = tk.Frame(grid, bg=BG)
        right_col.grid(row=0, column=1, sticky="nsew", padx=(6, 0))

        # --- Left Card 1: PC Browser Secondary Monitor ---
        c_pc = tk.Frame(left_col, bg=CARD, highlightbackground=BORDER, highlightthickness=1)
        c_pc.pack(fill=tk.X, pady=(0, 10))

        tk.Label(
            c_pc, text="🖥️ 电脑浏览器副屏（免装扩展 · 秒开）", bg=CARD, fg=GOLD_BRIGHT,
            font=("Microsoft YaHei UI", 10, "bold")
        ).pack(anchor="w", padx=14, pady=(12, 4))
        tk.Label(
            c_pc,
            text="免装插件直接打开 100% 完整原版 Gucia 地图（保留原版图标、AI路线计算、设置与原作者支持），内置实时箭头与区域批清，和手机共用同一份进度。",
            bg=CARD, fg=MUTED, wraplength=self._s(355), justify=tk.LEFT, font=("Microsoft YaHei UI", 8),
        ).pack(anchor="w", padx=14, pady=(0, 10))

        pc_btns = tk.Frame(c_pc, bg=CARD)
        pc_btns.pack(fill=tk.X, padx=14, pady=(0, 12))
        self.btn_open_map = self._make_btn(pc_btns, "在浏览器打开副屏地图", self._on_open_local_map, gold=True)
        self.btn_open_map.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))
        self._make_btn(pc_btns, "调试页", self._on_open_debug).pack(side=tk.LEFT, padx=(0, 6))
        self._make_btn(pc_btns, "原站扩展", self._on_extension_help).pack(side=tk.LEFT)

        # --- Left Card 2: Phone / Tablet Wireless Secondary Monitor ---
        c_mob = tk.Frame(left_col, bg=CARD, highlightbackground=BORDER, highlightthickness=1)
        c_mob.pack(fill=tk.BOTH, expand=True)

        tk.Label(
            c_mob, text="📱 手机 / 平板无线副屏（iPhone / 安卓通用）", bg=CARD, fg=GOLD_BRIGHT,
            font=("Microsoft YaHei UI", 10, "bold")
        ).pack(anchor="w", padx=14, pady=(12, 4))

        mob_top = tk.Frame(c_mob, bg=CARD)
        mob_top.pack(fill=tk.X, padx=14, pady=(4, 8))
        self.btn_lan_toggle = self._make_btn(mob_top, "开启手机无线副屏", self._on_toggle_lan, gold=True)
        self.btn_lan_toggle.pack(side=tk.LEFT, padx=(0, 8))

        self.var_ip = tk.StringVar(value=self._lan_ips[0])
        self.cmb_ip = ttk.Combobox(
            mob_top,
            textvariable=self.var_ip,
            values=self._lan_ips,
            state="readonly",
            width=15,
            style="Dark.TCombobox",
        )
        self.cmb_ip.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.cmb_ip.bind("<<ComboboxSelected>>", self._on_switch_lan_ip)

        qr_row = tk.Frame(c_mob, bg=CARD)
        qr_row.pack(fill=tk.BOTH, expand=True, padx=14, pady=(2, 10))

        self.lbl_qr = tk.Label(
            qr_row,
            text="点击上方按钮开启\n同一 Wi-Fi 扫码即用\n支持添加到主屏幕",
            bg=CARD_INNER,
            fg=MUTED,
            width=22,
            height=10,
            font=("Microsoft YaHei UI", 9),
        )
        self.lbl_qr.pack(side=tk.LEFT, padx=(0, 12), pady=2)

        qr_info = tk.Frame(qr_row, bg=CARD)
        qr_info.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        tk.Label(qr_info, text="6 位配对码（主屏兜底）：", bg=CARD, fg=MUTED, font=("Microsoft YaHei UI", 8)).pack(anchor="w")
        self.lbl_pair_code = tk.Label(
            qr_info, text="未开启", bg=CARD, fg=GOLD_BRIGHT, font=("Consolas", 18, "bold")
        )
        self.lbl_pair_code.pack(anchor="w", pady=(2, 8))

        self.btn_copy_lan = self._make_btn(qr_info, "复制手机链接", self._on_copy_lan_url)
        self.btn_copy_lan.pack(fill=tk.X, pady=(0, 6))
        self.btn_rotate_lan = self._make_btn(qr_info, "刷新配对码 / 踢旧设备", self._on_rotate_lan)
        self.btn_rotate_lan.pack(fill=tk.X, pady=(0, 6))

        tk.Label(
            qr_info,
            text="首次开启若弹出 Windows 防火墙，请勾选「专用网络」允许。",
            bg=CARD, fg=MUTED, wraplength=self._s(175), justify=tk.LEFT, font=("Microsoft YaHei UI", 8),
        ).pack(anchor="w", pady=(4, 0))

        # --- Right Card 1: Progress & Upstream Sync ---
        c_data = tk.Frame(right_col, bg=CARD, highlightbackground=BORDER, highlightthickness=1)
        c_data.pack(fill=tk.X, pady=(0, 10))

        tk.Label(
            c_data, text="💾 扫图进度与上游数据同步", bg=CARD, fg=GOLD_BRIGHT,
            font=("Microsoft YaHei UI", 10, "bold")
        ).pack(anchor="w", padx=14, pady=(12, 4))

        self.lbl_progress = tk.Label(
            c_data, text="地表已清：0 / 0", bg=CARD, fg=TEXT, font=("Microsoft YaHei UI", 12, "bold")
        )
        self.lbl_progress.pack(anchor="w", padx=14, pady=(2, 2))

        self.lbl_sync = tk.Label(
            c_data, text="正在检查 Gucia 网站标点更新...", bg=CARD, fg=MUTED,
            wraplength=self._s(355), justify=tk.LEFT, font=("Microsoft YaHei UI", 8),
        )
        self.lbl_sync.pack(anchor="w", padx=14, pady=(0, 10))

        row_io = tk.Frame(c_data, bg=CARD)
        row_io.pack(fill=tk.X, padx=14, pady=(0, 6))
        self._make_btn(row_io, "导出进度 JSON", self._on_export_json, gold=True).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6)
        )
        self._make_btn(row_io, "导入进度 JSON", self._on_import_json).pack(
            side=tk.LEFT, fill=tk.X, expand=True
        )

        row_up = tk.Frame(c_data, bg=CARD)
        row_up.pack(fill=tk.X, padx=14, pady=(0, 12))
        self.btn_refresh_assets = self._make_btn(row_up, "🔄 更新地图与标点", self._on_refresh_assets)
        self.btn_refresh_assets.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))
        self._make_btn(row_up, "数据目录", self._on_open_data_dir).pack(side=tk.LEFT, padx=(0, 6))
        self._make_btn(row_up, "清空", self._on_clear_progress, danger=True).pack(side=tk.LEFT)

        # --- Right Card 2: Live Minimap Preview ---
        c_prev = tk.Frame(right_col, bg=CARD, highlightbackground=BORDER, highlightthickness=1)
        c_prev.pack(fill=tk.BOTH, expand=True)

        tk.Label(
            c_prev, text="🎯 实时小地图抓屏预览", bg=CARD, fg=GOLD_BRIGHT,
            font=("Microsoft YaHei UI", 10, "bold")
        ).pack(anchor="w", padx=14, pady=(12, 6))

        prev_row = tk.Frame(c_prev, bg=CARD)
        prev_row.pack(fill=tk.BOTH, expand=True, padx=14, pady=(0, 12))

        # 初始无图片时不传像素尺寸，避免 Tk 按字符宽高撑爆布局
        self.lbl_mini = tk.Label(prev_row, bg=CARD_INNER, text="加载中...", fg=MUTED, width=20, height=10)
        self.lbl_mini.pack(side=tk.LEFT, padx=(0, self._s(14)))

        prev_meta = tk.Frame(prev_row, bg=CARD)
        prev_meta.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        self.lbl_clients = tk.Label(
            prev_meta, text="已连设备：本机 0 · 手机 0", bg=CARD, fg=TEXT, font=("Microsoft YaHei UI", 9, "bold")
        )
        self.lbl_clients.pack(anchor="w", pady=(6, 6))
        self.lbl_scale = tk.Label(
            prev_meta, text="小地图比例：待自动标定", bg=CARD, fg=MUTED, font=("Microsoft YaHei UI", 9)
        )
        self.lbl_scale.pack(anchor="w", pady=(0, 6))

        mode_row = tk.Frame(prev_meta, bg=CARD)
        mode_row.pack(fill=tk.X, pady=(0, 8))
        tk.Label(
            mode_row, text="小地图模式：", bg=CARD, fg=MUTED, font=("Microsoft YaHei UI", 8)
        ).pack(side=tk.LEFT)
        self._mode_label_to_val = {
            "自动兼容": "auto",
            "固定朝北": "north_up",
            "锁定视角": "rotating",
        }
        self._mode_val_to_label = {v: k for k, v in self._mode_label_to_val.items()}
        self.var_minimap_mode = tk.StringVar(
            value=self._mode_val_to_label.get(self.service.cfg.minimap_mode, "自动兼容")
        )
        self.cb_minimap_mode = ttk.Combobox(
            mode_row,
            textvariable=self.var_minimap_mode,
            values=list(self._mode_label_to_val.keys()),
            state="readonly",
            width=9,
            style="Dark.TCombobox",
        )
        self.cb_minimap_mode.pack(side=tk.LEFT, padx=(4, 0))
        self.cb_minimap_mode.bind("<<ComboboxSelected>>", self._on_switch_minimap_mode)

        tk.Label(
            prev_meta,
            text="使用方法：\n1. 点左上打开浏览器或手机扫码\n2. 进游戏自动识别小地图直接锁点\n3. 如在空旷处未锁可按 M 快速重锁",
            bg=CARD, fg=MUTED, justify=tk.LEFT, font=("Microsoft YaHei UI", 8),
        ).pack(anchor="w")

        # Footer attribution
        foot = tk.Frame(self.root, bg=BG)
        foot.pack(fill=tk.X, padx=14, pady=(2, 8))
        self.lbl_toast = tk.Label(
            foot,
            text="底图与标点数据来源：Gucia Library · 五号 Hyperlayer (MulanPSL-1.0) · 纯视觉截屏，零注入零读内存",
            bg=BG, fg=MUTED, font=("Microsoft YaHei UI", 8),
        )
        self.lbl_toast.pack(side=tk.LEFT)

    def _set_footer_msg(self, msg: str) -> None:
        if not self._closed:
            self.lbl_toast.configure(text=msg)

    def _enqueue_ui(self, fn: Any) -> None:
        if not self._closed:
            self._ui_queue.put(fn)

    def _drain_ui_queue(self) -> None:
        while not self._closed:
            try:
                fn = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            try:
                if not self._closed:
                    fn()
            except Exception:
                pass

    def _start_service(self) -> None:
        def on_status(msg: str) -> None:
            self._enqueue_ui(lambda m=msg: self.lbl_sync.configure(text=m))

        def on_ready(ok: bool, err: str | None) -> None:
            if ok:
                self._enqueue_ui(self.refresh_ui_once)
            else:
                self._enqueue_ui(
                    lambda e=err: messagebox.showerror("启动失败", f"导航服务启动失败：\n{e}")
                )

        self.service.start_background(on_status=on_status, on_ready=on_ready)

    def _schedule_poll(self) -> None:
        if self._closed:
            return
        self._drain_ui_queue()
        self.refresh_ui_once()
        self._poll_job = self.root.after(500, self._schedule_poll)

    def refresh_ui_once(self) -> None:
        if self._closed:
            return
        snap = self.service.get_ui_snapshot()
        pose = snap["pose"]
        st = str(pose.get("state", "idle"))
        game = snap.get("game") or {}
        if game.get("capture_mode") == "game_window" and not game.get("running"):
            self.dot_canvas.itemconfig(self._dot_id, fill=WARN)
            self.lbl_status.configure(text=f"等待游戏启动 ({game.get('process_name', 'SilverPalaceClient-Win64-Shipping.exe')})")
            self.lbl_backend.configure(text="[等待游戏]")
        elif game.get("capture_mode") == "game_window" and game.get("minimized"):
            self.dot_canvas.itemconfig(self._dot_id, fill=ERR)
            self.lbl_status.configure(text="游戏窗口已最小化，恢复后自动继续")
            self.lbl_backend.configure(text="[已最小化]")
        else:
            self.dot_canvas.itemconfig(self._dot_id, fill=self.controller.status_color(st))
            self.lbl_status.configure(
                text=self.controller.format_pose_status(pose, bool(snap.get("lock_confirmed")))
            )
            if snap.get("backend") == "winrt_window" and game.get("width") and game.get("height"):
                self.lbl_backend.configure(text=f"[后台窗口 {game['width']}×{game['height']}]")
            else:
                self.lbl_backend.configure(text=f"[{snap['backend']}]")

        surf_c = snap["surface_collected_count"]
        surf_t = snap["surface_total"]
        tot_c = snap["total_collected"]
        extra = f"（含室内共 {tot_c}）" if tot_c > surf_c else ""
        self.lbl_progress.configure(text=f"地表已清：{surf_c} / {surf_t}{extra}")
        self.lbl_sync.configure(text=snap["sync_status"])

        self.lbl_clients.configure(
            text=f"已连设备：本机 {snap['clients_loopback']} · 手机 {snap['clients_lan']}"
        )
        sc = snap["scale"]
        active_mode = str(pose.get("mode", "north_up"))
        mode_tag = "锁定视角" if active_mode == "rotating" else "固定朝北"
        self.lbl_scale.configure(
            text=f"小地图比例：{sc}x · {mode_tag}" if sc else f"小地图比例：待自动标定 · {mode_tag}"
        )
        cfg_mode_lbl = self._mode_val_to_label.get(str(snap.get("minimap_mode", "auto")), "自动兼容")
        if self.var_minimap_mode.get() != cfg_mode_lbl:
            self.var_minimap_mode.set(cfg_mode_lbl)

        # 按当前 DPI 倍率渲染高清小地图预览与二维码，避免高缩放下糊图或裁切
        mini_px = self._s(160)
        pil_mini = _render_minimap_preview_pil(snap.get("mini_bgr"), size=mini_px)
        self._mini_photo = ImageTk.PhotoImage(pil_mini)
        self.lbl_mini.configure(image=self._mini_photo, text="", width=mini_px, height=mini_px)

        # Update LAN QR state
        lan = snap["lan"]
        if lan["enabled"]:
            self.btn_lan_toggle.configure(text="关闭手机无线副屏", bg="#3a1f24", fg="#ffb4b4")
            self.lbl_pair_code.configure(text=lan["pair_code"])
            url = lan["pair_url"]
            if url != self._last_qr_url:
                self._last_qr_url = url
                qr_px = self._s(168)
                qr_scale = max(5, int(round(5 * self._ui_scale)))
                qr_img = render_qr_pil(url, scale=qr_scale, border=2).resize(
                    (qr_px, qr_px), Image.Resampling.NEAREST
                )
                self._qr_photo = ImageTk.PhotoImage(qr_img)
                self.lbl_qr.configure(image=self._qr_photo, text="", width=qr_px, height=qr_px)
        else:
            self._last_qr_url = ""
            self.btn_lan_toggle.configure(text="开启手机无线副屏", bg=GOLD, fg="#16120a")
            self.lbl_pair_code.configure(text="未开启")
            self.lbl_qr.configure(
                image="",
                text="点击上方按钮开启\n同一 Wi-Fi 扫码即用\n支持添加到主屏幕",
                width=22,
                height=10,
            )

    def _on_open_local_map(self) -> None:
        webbrowser.open(self.service.local_map_url)
        self._set_footer_msg(f"已在浏览器打开：{self.service.local_map_url}")

    def _on_open_debug(self) -> None:
        webbrowser.open(self.service.debug_url)

    def _on_extension_help(self) -> None:
        ext_dir = Path(__file__).resolve().parent.parent / "extension"
        messagebox.showinfo(
            "原站 Chrome 扩展兼容说明",
            "本软件内置的本地副屏地图已完全免装插件。\n\n"
            "如果你仍习惯直接用 gucia-library.pages.dev 官方网页，本软件同样实时兼容原 Chrome 扩展：\n"
            f"1. 浏览器打开 chrome://extensions 并开启「开发者模式」\n"
            f"2. 点击「加载未打包的扩展程序」，选择：\n{ext_dir}\n"
            "3. 打开 gucia-library.pages.dev 即可自动连接本软件。",
        )

    def _on_toggle_lan(self) -> None:
        lan = self.service.get_lan_status()
        if lan["enabled"]:
            try:
                self.service.disable_lan()
                self._set_footer_msg("已关闭手机无线副屏，所有局域网连接已断开")
            except Exception as exc:
                messagebox.showerror("关闭失败", str(exc))
        else:
            ip = self.var_ip.get().strip()
            try:
                self.service.enable_lan(ip)
                self._set_footer_msg(f"手机无线副屏已开启：{ip}:{self.service.port}")
            except Exception as exc:
                messagebox.showerror("开启失败", f"无法绑定局域网地址 {ip}：\n{exc}")
        self.refresh_ui_once()

    def _on_switch_lan_ip(self, _evt: Any = None) -> None:
        if not self.service.get_lan_status()["enabled"]:
            return
        ip = self.var_ip.get().strip()
        try:
            self.service.enable_lan(ip)
            self._set_footer_msg(f"已切换手机副屏网卡至 {ip}")
            self.refresh_ui_once()
        except Exception as exc:
            messagebox.showerror("切换网卡失败", str(exc))

    def _on_switch_minimap_mode(self, _evt: Any = None) -> None:
        lbl = self.var_minimap_mode.get().strip()
        mode = self._mode_label_to_val.get(lbl, "auto")
        self.service.set_minimap_mode(mode)
        self._set_footer_msg(f"小地图视角模式已切换为「{lbl}」")
        self.refresh_ui_once()

    def _on_copy_lan_url(self) -> None:
        lan = self.service.get_lan_status()
        if not lan["enabled"]:
            messagebox.showinfo("提示", "请先点击「开启手机无线副屏」")
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(lan["pair_url"])
        self._set_footer_msg("已复制手机配对链接到剪贴板")

    def _on_rotate_lan(self) -> None:
        if not self.service.get_lan_status()["enabled"]:
            messagebox.showinfo("提示", "请先开启手机无线副屏")
            return
        self.service.rotate_lan()
        self._set_footer_msg("已刷新配对令牌与 6 位配对码，旧手机连接已立即断开")
        self.refresh_ui_once()

    def _on_export_json(self) -> None:
        today = datetime.date.today().strftime("%Y%m%d")
        dest = filedialog.asksaveasfilename(
            parent=self.root,
            title="导出 Gucia Library 互通进度 JSON",
            defaultextension=".json",
            initialfile=f"silver-palace-progress-{today}.json",
            filetypes=[("JSON 进度文件", "*.json"), ("所有文件", "*.*")],
        )
        if not dest:
            return
        try:
            msg = self.controller.export_progress_file(Path(dest))
            self._set_footer_msg(msg)
            messagebox.showinfo("导出成功", msg)
        except Exception as exc:
            messagebox.showerror("导出失败", str(exc))

    def _on_import_json(self) -> None:
        src = filedialog.askopenfilename(
            parent=self.root,
            title="选择 Gucia Library 进度 JSON 文件",
            filetypes=[("JSON 进度文件", "*.json"), ("所有文件", "*.*")],
        )
        if not src:
            return
        choice = messagebox.askyesnocancel(
            "选择导入模式",
            "请选择导入方式：\n\n"
            "• 点【是】：合并导入（推荐，保留软件里已清的记录，补上文件里新增的已清项）\n"
            "• 点【否】：覆盖恢复（与 Gucia 原版一致，完全替换当前进度）\n"
            "• 点【取消】：放弃导入",
            parent=self.root,
        )
        if choice is None:
            return
        mode = "merge" if choice else "replace"
        try:
            msg = self.controller.import_progress_file(Path(src), mode=mode)
            self._set_footer_msg(msg)
            self.refresh_ui_once()
            messagebox.showinfo("导入成功", msg)
        except (ProgressValidationError, json.JSONDecodeError) as exc:
            messagebox.showerror("进度文件校验失败", str(exc))
        except Exception as exc:
            messagebox.showerror("导入失败", str(exc))

    def _on_refresh_assets(self) -> None:
        self.btn_refresh_assets.configure(state=tk.DISABLED, text="正在检查...")
        self._set_footer_msg("正在连接 Gucia Library 检查地图与标点更新...")

        def _job() -> None:
            try:
                res = self.service.refresh_assets_sync()
                surf_n = len(res.surface_marker_ids)
                if res.warning:
                    msg = f"同步提醒：{res.warning}"
                elif res.offline:
                    msg = f"当前无法连接网站，继续使用本地缓存（地表 {surf_n} 个标点）"
                elif res.updated_files:
                    msg = f"已同步网站最新更新（{', '.join(res.updated_files)}，地表 {surf_n} 个标点）"
                else:
                    msg = f"地图与标点已是最新版本（地表 {surf_n} 个标点）"
            except Exception as exc:
                msg = f"检查更新失败：{exc}"

            def _done() -> None:
                self.btn_refresh_assets.configure(state=tk.NORMAL, text="🔄 更新地图与标点")
                self.lbl_sync.configure(text=msg)
                self._set_footer_msg(msg)
                self.refresh_ui_once()

            self._enqueue_ui(_done)

        threading.Thread(target=_job, daemon=True, name="sp-nav-manual-sync").start()

    def _on_open_data_dir(self) -> None:
        d = Path(self.service.data_dir).resolve()
        d.mkdir(parents=True, exist_ok=True)
        try:
            os.startfile(str(d))
        except Exception:
            pass

    def _on_clear_progress(self) -> None:
        if not messagebox.askyesno(
            "确认清空进度",
            "确定要清空全部已清点位进度吗？（建议先点「导出进度 JSON」备份）",
            parent=self.root,
        ):
            return
        msg = self.controller.clear_progress()
        self._set_footer_msg(msg)
        self.refresh_ui_once()

    def _on_relock(self) -> None:
        self.service.send_command("lock_bigmap")
        self._set_footer_msg("已触发大地图重锁，请在游戏内按一次 M 打开大地图")

    def _on_toggle_pause(self) -> None:
        self.service.send_command("toggle_pause")
        self.refresh_ui_once()

    def _on_select_roi(self) -> None:
        roi = select_minimap_roi(self.service.config_path, master=self.root)
        if roi is not None:
            self.service.update_roi(roi)
            self._set_footer_msg(f"已更新小地图框选 ({roi.width}×{roi.height}) 并热生效")

    def _on_switch_monitor(self, _evt: Any = None) -> None:
        idx = self.cmb_monitor.current()
        if 0 <= idx < len(self._monitors):
            mon_index = self._monitors[idx]["index"]
            try:
                self.service.switch_monitor(mon_index)
                self._set_footer_msg(f"已切换游戏抓屏至显示器 #{mon_index}")
            except Exception as exc:
                messagebox.showerror("切换显示器失败", str(exc))

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._poll_job is not None:
            try:
                self.root.after_cancel(self._poll_job)
            except Exception:
                pass
        try:
            self.service.stop()
        except Exception:
            pass
        try:
            self.root.destroy()
        except Exception:
            pass

    def run(self) -> None:
        self.root.mainloop()


def find_app_browser_executable() -> str | None:
    """Find Microsoft Edge or Google Chrome executable for crisp native --app desktop window."""
    candidates = [
        shutil.which("msedge"),
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        shutil.which("chrome"),
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ]
    for cand in candidates:
        if cand and os.path.exists(cand):
            return cand
    return None


def compute_app_window_size(target_w: int = 1080, target_h: int = 760) -> tuple[int, int]:
    """按主屏逻辑工作区尺寸（扣掉任务栏与系统 DPI 缩放）计算合适的 App 窗口大小。"""
    try:
        user32 = ctypes.windll.user32
        rect = ctypes.wintypes.RECT()
        ok = user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0)  # SPI_GETWORKAREA
        if ok:
            try:
                dpi = float(user32.GetDpiForSystem())
            except Exception:
                dpi = 96.0
            scale = max(1.0, dpi / 96.0)
            work_w = max(640, int((rect.right - rect.left) / scale))
            work_h = max(480, int((rect.bottom - rect.top) / scale))
            win_w = min(target_w, max(640, work_w - 40))
            win_h = min(target_h, max(480, work_h - 40))
            return (win_w, win_h)
    except Exception:
        pass
    return (target_w, target_h)


def launch_modern_app_window(url: str, data_dir: Path) -> subprocess.Popen[Any] | None:
    """Launch a frameless-chrome native desktop app window backed by Edge/Chrome --app mode."""
    exe = find_app_browser_executable()
    if not exe:
        webbrowser.open(url)
        return None
    profile_dir = (Path(data_dir) / "app_window_profile").resolve()
    profile_dir.mkdir(parents=True, exist_ok=True)
    win_w, win_h = compute_app_window_size()
    cmd = [
        exe,
        f"--app={url}",
        f"--user-data-dir={profile_dir}",
        f"--window-size={win_w},{win_h}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-features=msEdgeSidebarV2",
    ]
    return subprocess.Popen(cmd)


def main() -> None:
    _enable_dpi_awareness()
    parser = argparse.ArgumentParser(description="Silver Palace Unified Desktop Navigator")
    parser.add_argument("--config", type=Path, default=Path("config.json"))
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--replay-bigmap", type=Path, default=None)
    parser.add_argument("--replay-gameplay", type=Path, default=None)
    parser.add_argument("--tk", action="store_true", help="Force legacy Tkinter fallback window")
    args = parser.parse_args()

    if args.tk:
        svc = NavEngineService(
            config_path=args.config,
            data_dir=args.data_dir,
            replay_bigmap=args.replay_bigmap,
            replay_gameplay=args.replay_gameplay,
        )
        app = SilverPalaceDesktopApp(service=svc, config_path=args.config, data_dir=args.data_dir)
        app.run()
        return

    svc = NavEngineService(
        config_path=args.config,
        data_dir=args.data_dir,
        replay_bigmap=args.replay_bigmap,
        replay_gameplay=args.replay_gameplay,
        auto_exit_on_control_close=True,
    )
    ready_evt = threading.Event()
    err_box: dict[str, str | None] = {"err": None}

    def _on_ready(ok: bool, err: str | None) -> None:
        if not ok:
            err_box["err"] = err or "未知错误"
        ready_evt.set()

    svc.start_background(on_ready=_on_ready)
    ready_evt.wait(timeout=30.0)
    if err_box["err"] is not None:
        messagebox.showerror("白银之城导航启动失败", f"引擎启动失败：\n{err_box['err']}")
        svc.stop()
        return

    app_url = f"http://127.0.0.1:{svc.port}/app"
    launch_modern_app_window(app_url, args.data_dir)
    try:
        svc.wait_until_stopped()
    except KeyboardInterrupt:
        svc.stop()


if __name__ == "__main__":
    main()
