from __future__ import annotations

import argparse
import ctypes
import sys
import tkinter as tk
from pathlib import Path
from typing import Any

from tracker.capture import ScreenCapturer, ensure_dpi_awareness, list_monitors
from tracker.config import RoiRect, clamp_roi, default_minimap_roi, load_config, save_config


def _position_overlay_native(root: tk.Misc, left: int, top: int, width: int, height: int) -> None:
    """Place borderless Tk overlay on exact physical monitor coords (handles negative X/Y & mixed DPI)."""
    x_str = f"+{left}" if left >= 0 else f"-{abs(left)}"
    y_str = f"+{top}" if top >= 0 else f"-{abs(top)}"
    try:
        # Fallback geometry first (valid non-negative Tk syntax; negative handled by Win32 below)
        if left >= 0 and top >= 0:
            root.geometry(f"{width}x{height}{x_str}{y_str}")
        else:
            root.geometry(f"{width}x{height}+0+0")
    except Exception:
        pass
    root.update_idletasks()
    if sys.platform == "win32":
        try:
            hwnd = int(root.winfo_id())
            # HWND_TOPMOST = -1, SWP_SHOWWINDOW = 0x0040
            ctypes.windll.user32.SetWindowPos(
                ctypes.c_void_p(hwnd),
                ctypes.c_void_p(-1),
                int(left),
                int(top),
                int(width),
                int(height),
                0x0040,
            )
            root.update_idletasks()
        except Exception:
            pass


def _get_cursor_rel_xy(root: tk.Misc, mon_left: int, mon_top: int, evt: tk.Event) -> tuple[int, int]:
    """Read physical cursor offset relative to target monitor (immune to mixed-DPI Tk event scaling)."""
    if sys.platform == "win32":
        try:
            class _POINT(ctypes.Structure):
                _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

            pt = _POINT()
            if ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
                return (int(pt.x) - int(mon_left), int(pt.y) - int(mon_top))
        except Exception:
            pass
    return (int(evt.x), int(evt.y))


def select_minimap_roi(config_path: Path, master: tk.Misc | None = None) -> RoiRect | None:
    if master is None:
        ensure_dpi_awareness()
    cfg = load_config(config_path)
    monitors = list_monitors()
    if not monitors:
        capturer = ScreenCapturer(monitor_index=cfg.monitor_index, backend="mss")
        mon = capturer.monitor_rect
        resolved_index = capturer.monitor_index
        capturer.close()
        monitors = [
            {
                "index": resolved_index,
                "left": int(mon["left"]),
                "top": int(mon["top"]),
                "width": int(mon["width"]),
                "height": int(mon["height"]),
                "is_primary": True,
            }
        ]

    cur_pos = 0
    for i, m in enumerate(monitors):
        if cfg.monitor_index == m["index"] or (cfg.monitor_index == 0 and m.get("is_primary")):
            cur_pos = i
            break

    state: dict[str, Any] = {
        "pos": cur_pos,
        "mon": monitors[cur_pos],
        "roi": None,
        "confirmed": False,
    }

    def _init_roi_for_mon(mon: dict[str, Any]) -> RoiRect:
        mw, mh = int(mon["width"]), int(mon["height"])
        existing = cfg.minimap_roi if cfg.monitor_index == int(mon["index"]) else None
        return clamp_roi(existing, mw, mh) if existing else default_minimap_roi(mw, mh)

    state["roi"] = _init_roi_for_mon(state["mon"])

    root: tk.Tk | tk.Toplevel = tk.Toplevel(master) if master is not None else tk.Tk()
    root.title("框选白银之城左上角小地图")
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    root.attributes("-alpha", 0.35)

    canvas = tk.Canvas(root, bg="#0d1320", highlightthickness=0, cursor="crosshair")
    canvas.pack(fill=tk.BOTH, expand=True)

    rect_id: int | None = None
    oval_id: int | None = None
    hint_id: int | None = None
    drag_start: tuple[int, int] | None = None

    def _canvas_scale() -> tuple[float, float]:
        """Ratio from physical monitor pixels to Tk canvas logical coords (handles mixed DPI)."""
        mw = max(1, int(state["mon"]["width"]))
        mh = max(1, int(state["mon"]["height"]))
        cw = max(1, int(canvas.winfo_width()))
        ch = max(1, int(canvas.winfo_height()))
        if cw < 32 or ch < 32:
            return (1.0, 1.0)
        return (cw / float(mw), ch / float(mh))

    def draw_hint() -> None:
        nonlocal hint_id
        if hint_id is not None:
            canvas.delete(hint_id)
        m = state["mon"]
        sx, _ = _canvas_scale()
        mw, mh = int(m["width"]), int(m["height"])
        tag = "主屏" if m.get("is_primary") else "副屏"
        tab_tip = " | 按 Tab 切换另一块显示器" if len(monitors) > 1 else ""
        hint = (
            f"当前屏幕：显示器 #{m['index']} ({tag} {mw}×{mh}){tab_tip}\n"
            "请按住鼠标左键沿【左上角圆形小地图外缘】拖出一个正方形框\n"
            "按 Enter 确认保存 | 按 R 恢复默认预设 | 按 Esc 取消"
        )
        hint_id = canvas.create_text(
            int(round((mw * 0.5) * sx)),
            72,
            text=hint,
            fill="#f7df8b",
            font=("Microsoft YaHei", 15, "bold"),
            justify=tk.CENTER,
        )

    def draw_box(roi: RoiRect) -> None:
        nonlocal rect_id, oval_id
        if rect_id is not None:
            canvas.delete(rect_id)
        if oval_id is not None:
            canvas.delete(oval_id)
        sx, sy = _canvas_scale()
        x0 = roi.x * sx
        y0 = roi.y * sy
        x1 = (roi.x + roi.width) * sx
        y1 = (roi.y + roi.height) * sy
        rect_id = canvas.create_rectangle(x0, y0, x1, y1, outline="#f7df8b", width=3)
        oval_id = canvas.create_oval(x0, y0, x1, y1, outline="#55e6ff", width=2, dash=(4, 4))

    def place_on_current_monitor() -> None:
        m = state["mon"]
        _position_overlay_native(root, int(m["left"]), int(m["top"]), int(m["width"]), int(m["height"]))
        draw_hint()
        if state["roi"] is not None:
            draw_box(state["roi"])
        root.focus_force()

    def on_switch_monitor(_evt: tk.Event | None = None) -> str:
        nonlocal drag_start
        if len(monitors) <= 1:
            return "break"
        drag_start = None
        state["pos"] = (int(state["pos"]) + 1) % len(monitors)
        state["mon"] = monitors[state["pos"]]
        state["roi"] = _init_roi_for_mon(state["mon"])
        place_on_current_monitor()
        return "break"

    def on_down(evt: tk.Event) -> None:
        nonlocal drag_start
        m = state["mon"]
        drag_start = _get_cursor_rel_xy(root, int(m["left"]), int(m["top"]), evt)

    def on_drag(evt: tk.Event) -> None:
        if drag_start is None:
            return
        m = state["mon"]
        mw, mh = int(m["width"]), int(m["height"])
        cx, cy = _get_cursor_rel_xy(root, int(m["left"]), int(m["top"]), evt)
        x0, y0 = drag_start
        dx = cx - x0
        dy = cy - y0
        side = max(48, max(abs(dx), abs(dy)))
        rx = x0 if dx >= 0 else x0 - side
        ry = y0 if dy >= 0 else y0 - side
        roi = clamp_roi(RoiRect(rx, ry, side, side), mw, mh)
        state["roi"] = roi
        draw_box(roi)

    def on_confirm(_evt: tk.Event | None = None) -> None:
        roi = state["roi"]
        if roi is not None:
            cfg.monitor_index = int(state["mon"]["index"])
            cfg.minimap_roi = roi
            cfg.minimap_scale = None  # force clean recalibration after ROI/monitor change
            save_config(cfg, config_path)
            state["confirmed"] = True
            print(f"[框选小地图] 已保存显示器 #{cfg.monitor_index} minimap_roi={roi} 至 {config_path}")
        root.destroy()

    def on_reset(_evt: tk.Event | None = None) -> None:
        m = state["mon"]
        roi = default_minimap_roi(int(m["width"]), int(m["height"]))
        state["roi"] = roi
        draw_box(roi)

    def on_cancel(_evt: tk.Event | None = None) -> None:
        state["roi"] = None
        state["confirmed"] = False
        root.destroy()

    canvas.bind("<ButtonPress-1>", on_down)
    canvas.bind("<B1-Motion>", on_drag)
    root.bind("<Return>", on_confirm)
    root.bind("<Tab>", on_switch_monitor)
    root.bind("<r>", on_reset)
    root.bind("<R>", on_reset)
    root.bind("<Escape>", on_cancel)

    place_on_current_monitor()
    root.after(40, place_on_current_monitor)
    if master is not None:
        root.grab_set()
        master.wait_window(root)
    else:
        root.mainloop()
    return state["roi"] if state["confirmed"] else None


def main() -> None:
    parser = argparse.ArgumentParser(description="Interactive minimap ROI selector")
    parser.add_argument("--config", type=Path, default=Path("config.json"))
    args = parser.parse_args()
    select_minimap_roi(args.config)


if __name__ == "__main__":
    main()
