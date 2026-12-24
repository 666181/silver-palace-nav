from __future__ import annotations

import argparse
import ctypes
import tkinter as tk
from pathlib import Path

from tracker.capture import ScreenCapturer
from tracker.config import RoiRect, clamp_roi, default_minimap_roi, load_config, save_config
from tracker.window_capture import find_game_window


def _enable_dpi_awareness() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # Per-monitor DPI aware
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def select_minimap_roi(config_path: Path, master: tk.Misc | None = None) -> RoiRect | None:
    if master is None:
        _enable_dpi_awareness()
    cfg = load_config(config_path)
    # 窗口采集模式下优先直接对齐游戏客户区，确保窗口化时坐标 1:1 吻合
    game_win = find_game_window(cfg.game_process_name) if cfg.capture_mode == "game_window" else None
    if game_win is not None and not game_win.minimized and game_win.client_width >= 200 and game_win.client_height >= 150:
        mon_w, mon_h = game_win.client_width, game_win.client_height
        mon_left, mon_top = game_win.client_left, game_win.client_top
    else:
        capturer = ScreenCapturer(monitor_index=cfg.monitor_index, backend="mss")
        mon = capturer.monitor_rect
        capturer.close()
        mon_w, mon_h = mon["width"], mon["height"]
        mon_left, mon_top = mon["left"], mon["top"]
    current = cfg.minimap_roi or default_minimap_roi(mon_w, mon_h)
    selected: dict[str, RoiRect | None] = {"roi": current}

    root: tk.Tk | tk.Toplevel = tk.Toplevel(master) if master is not None else tk.Tk()
    root.title("框选白银之城左上角小地图")
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    root.attributes("-alpha", 0.35)
    root.geometry(f"{mon_w}x{mon_h}+{mon_left}+{mon_top}")

    canvas = tk.Canvas(root, bg="#0d1320", highlightthickness=0, cursor="crosshair")
    canvas.pack(fill=tk.BOTH, expand=True)

    hint = (
        "请在主屏按住鼠标左键，沿【左上角圆形小地图的外缘】拖出一个正方形框\n"
        "按 Enter 确认保存 | 按 R 恢复 16:9 默认预设 | 按 Esc 取消"
    )
    canvas.create_text(
        mon_w // 2,
        max(64, int(mon_h * 0.045)),
        text=hint,
        fill="#f7df8b",
        font=("Microsoft YaHei", 16, "bold"),
        justify=tk.CENTER,
    )

    rect_id: int | None = None
    oval_id: int | None = None
    drag_start: tuple[int, int] | None = None

    def draw_box(roi: RoiRect) -> None:
        nonlocal rect_id, oval_id
        if rect_id is not None:
            canvas.delete(rect_id)
        if oval_id is not None:
            canvas.delete(oval_id)
        rect_id = canvas.create_rectangle(
            roi.x, roi.y, roi.x + roi.width, roi.y + roi.height, outline="#f7df8b", width=3
        )
        oval_id = canvas.create_oval(
            roi.x, roi.y, roi.x + roi.width, roi.y + roi.height, outline="#55e6ff", width=2, dash=(4, 4)
        )

    draw_box(current)

    def on_down(evt: tk.Event) -> None:
        nonlocal drag_start
        drag_start = (int(evt.x), int(evt.y))

    def on_drag(evt: tk.Event) -> None:
        if drag_start is None:
            return
        x0, y0 = drag_start
        dx = int(evt.x) - x0
        dy = int(evt.y) - y0
        side = max(48, max(abs(dx), abs(dy)))
        rx = x0 if dx >= 0 else x0 - side
        ry = y0 if dy >= 0 else y0 - side
        roi = clamp_roi(RoiRect(rx, ry, side, side), mon_w, mon_h)
        selected["roi"] = roi
        draw_box(roi)

    def on_confirm(_evt: tk.Event | None = None) -> None:
        roi = selected["roi"]
        if roi is not None:
            cfg.minimap_roi = roi
            cfg.minimap_scale = None  # force clean recalibration after ROI change
            save_config(cfg, config_path)
            print(f"[框选小地图] 已保存 minimap_roi={roi} 至 {config_path}")
        root.destroy()

    def on_reset(_evt: tk.Event | None = None) -> None:
        roi = default_minimap_roi(mon_w, mon_h)
        selected["roi"] = roi
        draw_box(roi)

    def on_cancel(_evt: tk.Event | None = None) -> None:
        selected["roi"] = None
        root.destroy()

    canvas.bind("<ButtonPress-1>", on_down)
    canvas.bind("<B1-Motion>", on_drag)
    root.bind("<Return>", on_confirm)
    root.bind("<r>", on_reset)
    root.bind("<R>", on_reset)
    root.bind("<Escape>", on_cancel)
    root.focus_force()
    if master is not None:
        root.grab_set()
        master.wait_window(root)
    else:
        root.mainloop()
    return selected["roi"]


def main() -> None:
    parser = argparse.ArgumentParser(description="Interactive minimap ROI selector")
    parser.add_argument("--config", type=Path, default=Path("config.json"))
    args = parser.parse_args()
    select_minimap_roi(args.config)


if __name__ == "__main__":
    main()
