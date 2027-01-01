from __future__ import annotations

import ctypes
import os
import re
import sys
import threading
import time
from typing import Any

import mss
import numpy as np

from tracker.config import RoiRect, clamp_roi

_DPI_INIT_LOCK = threading.Lock()
_DPI_INITIALIZED = False


def ensure_dpi_awareness() -> None:
    """Enable Per-Monitor DPI Awareness V2 on Windows so mixed-DPI monitors report real pixels."""
    global _DPI_INITIALIZED
    if _DPI_INITIALIZED or sys.platform != "win32":
        return
    with _DPI_INIT_LOCK:
        if _DPI_INITIALIZED:
            return
        try:
            # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
            ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        except Exception:
            try:
                ctypes.windll.shcore.SetProcessDpiAwareness(2)
            except Exception:
                try:
                    ctypes.windll.user32.SetProcessDPIAware()
                except Exception:
                    pass
        _DPI_INITIALIZED = True


def _is_primary_monitor(mon: dict[str, Any]) -> bool:
    # Newer mss supplies is_primary. Older versions still report Windows'
    # primary monitor at desktop coordinate (0, 0).
    return bool(mon.get("is_primary", int(mon.get("left", 0)) == 0 and int(mon.get("top", 0)) == 0))


def _matching_winrt_output(output_info: str, mon: dict[str, Any]) -> tuple[int, int] | None:
    """Choose only an unambiguous DXGI adapter/output from public output_info.

    MSS enumeration is not DXGI enumeration, and DXGI output indexes restart
    for each adapter. Duplicate secondary geometries cannot be reliably mapped
    from this public metadata; use the monitor-coordinate MSS backend instead.
    """
    expected = (int(mon["width"]), int(mon["height"]), _is_primary_monitor(mon))
    pattern = re.compile(
        r"Device\[(\d+)\]\s+Output\[(\d+)\]\s*:\s*Res:\(\s*(\d+)\s*,\s*(\d+)\s*\)"
        r"\s+Rot:\s*\d+\s+Primary:\s*(True|False)\b", re.I
    )
    matches: list[tuple[int, int]] = []
    for m in pattern.finditer(str(output_info)):
        dev, out, w, h, primary = m.groups()
        if (int(w), int(h), primary.lower() == "true") == expected:
            matches.append((int(dev), int(out)))
    return matches[0] if len(matches) == 1 else None


class ScreenCapturer:
    """Zero-stall Windows Graphics Capture (dxcam[winrt]) screen capturer with mss fallback.

    Avoids GDI BitBlt (mss) on Windows 11 DX12 games where BitBlt breaks DirectFlip/MPO
    and causes GPU pipeline stalls. Falls back cleanly to per-thread mss when WinRT is
    unavailable or explicitly requested.
    """

    def __init__(self, monitor_index: int = 1, backend: str = "auto") -> None:
        ensure_dpi_awareness()
        self._local = threading.local()
        self._instances_lock = threading.Lock()
        self._instances: list[Any] = []
        self._requested_index = monitor_index

        # Resolve physical monitor geometry cleanly via mss metadata (no BitBlt grab).
        sct = self._get_sct()
        self._monitor_index = self._resolve_monitor_index(sct, monitor_index)
        self._mon_rect = dict(sct.monitors[self._monitor_index])

        self._backend_name = "mss"
        self._cam: Any = None
        self._cam_lock = threading.Lock()
        self._last_roi: np.ndarray | None = None
        self._last_roi_region: tuple[int, int, int, int] | None = None
        self._last_full: np.ndarray | None = None

        if backend in ("auto", "winrt"):
            self._try_init_winrt()

    @property
    def backend_name(self) -> str:
        return self._backend_name

    def _try_init_winrt(self) -> None:
        try:
            # Cap WGC capture interval inside Windows DWM (~8.3 FPS) so 7Hz smooth mode never starves frames.
            os.environ.setdefault("DXCAM_WINRT_MIN_UPDATE_INTERVAL_MS", "120")
            os.environ.setdefault("DXCAM_WINRT_BORDER_REQUIRED", "0")
            os.environ.setdefault("DXCAM_WINRT_CURSOR_CAPTURE", "0")
            import dxcam  # type: ignore

            output = _matching_winrt_output(dxcam.output_info(), self._mon_rect)
            if output is None:
                return
            device_idx, output_idx = output
            cam = dxcam.create(device_idx=device_idx, output_idx=output_idx, output_color="BGR", backend="winrt")
            if cam is not None:
                self._cam = cam
                self._backend_name = "winrt"
        except Exception:
            self._cam = None
            self._backend_name = "mss"

    def _get_sct(self) -> Any:
        sct = getattr(self._local, "sct", None)
        if sct is None:
            factory = getattr(mss, "MSS", mss.mss)
            sct = factory()
            self._local.sct = sct
            with self._instances_lock:
                self._instances.append(sct)
        return sct

    @staticmethod
    def _resolve_monitor_index(sct: mss.mss, requested: int) -> int:
        count = len(sct.monitors) - 1
        if count <= 0:
            return 0
        if 1 <= requested <= count:
            return requested
        for index, mon in enumerate(sct.monitors[1:], start=1):
            if _is_primary_monitor(mon):
                return index
        return 1

    @property
    def monitor_index(self) -> int:
        return self._monitor_index

    @property
    def monitor_rect(self) -> dict[str, int]:
        return dict(self._mon_rect)

    def monitor_size(self) -> tuple[int, int]:
        return (int(self._mon_rect["width"]), int(self._mon_rect["height"]))

    def _winrt_grab(self, region: tuple[int, int, int, int] | None, cache_attr: str) -> np.ndarray:
        if region is None:
            w, h = self.monitor_size()
        else:
            w, h = region[2] - region[0], region[3] - region[1]
        expected = (h, w, 3)
        with self._cam_lock:
            cam = self._cam
            if cam is not None:
                try:
                    frame = cam.grab(region=region)
                    if frame is None:
                        cached = getattr(self, cache_attr)
                        if (cached is not None and cached.shape == expected
                                and (region is None or self._last_roi_region == region)):
                            return cached
                        # Wait briefly for initial frame; no new frame can
                        # be normal for a static desktop.
                        for _ in range(25):
                            time.sleep(0.02)
                            frame = cam.grab(region=region)
                            if frame is not None:
                                break
                    if frame is not None:
                        if frame.shape != expected or frame.dtype != np.uint8:
                            raise RuntimeError(f"WinRT capture shape/type mismatch: {frame.shape}, expected {expected}")
                        setattr(self, cache_attr, frame)
                        if cache_attr == "_last_roi":
                            self._last_roi_region = region
                        return frame
                except Exception:
                    # A removed/reset GPU, rotation or driver failure should
                    # not leave a stale GPU frame or permanently wedged tracker.
                    self._cam = None
                    self._backend_name = "mss"
                    self._last_roi = None
                    self._last_roi_region = None
                    self._last_full = None
                    try:
                        cam.release()
                    except Exception:
                        pass
        # Correct monitor fallback. Temporary no-new-frame is not a driver fault.
        return self._mss_grab_region(region)

    def _mss_grab_region(self, region: tuple[int, int, int, int] | None) -> np.ndarray:
        sct = self._get_sct()
        mon = sct.monitors[self._monitor_index]
        if region is None:
            raw = sct.grab(mon)
        else:
            x0, y0, x1, y1 = region
            raw = sct.grab(
                {
                    "left": int(mon["left"]) + x0,
                    "top": int(mon["top"]) + y0,
                    "width": x1 - x0,
                    "height": y1 - y0,
                }
            )
        return np.asarray(raw, dtype=np.uint8)[:, :, :3].copy()

    def grab_full(self) -> np.ndarray:
        if self._cam is not None:
            return self._winrt_grab(None, "_last_full")
        return self._mss_grab_region(None)

    def grab_roi(self, roi: RoiRect) -> np.ndarray:
        mon_w, mon_h = self.monitor_size()
        safe = clamp_roi(roi, mon_w, mon_h)
        if self._cam is not None:
            # Always refresh the unified full-screen WinRT buffer so grab_roi() never steals
            # WGC frames from grab_full() and leaves _last_full frozen on a closed big map.
            full_img = self.grab_full()
            fh, fw = full_img.shape[:2]
            safe = clamp_roi(roi, fw, fh)
            return full_img[safe.y : safe.y + safe.height, safe.x : safe.x + safe.width].copy()
        region = (safe.x, safe.y, safe.x + safe.width, safe.y + safe.height)
        return self._mss_grab_region(region)

    def grab_full_and_roi(self, roi: RoiRect) -> tuple[np.ndarray, np.ndarray]:
        """Single-grab path when both full big-map and minimap ROI are needed in the same tick."""
        full_img = self.grab_full()
        fh, fw = full_img.shape[:2]
        safe = clamp_roi(roi, fw, fh)
        mini_img = full_img[safe.y : safe.y + safe.height, safe.x : safe.x + safe.width].copy()
        return (full_img, mini_img)

    def grab_mini_and_loot(self, mini_roi: RoiRect, loot_roi: RoiRect) -> tuple[np.ndarray, np.ndarray, int]:
        """Grab minimap ROI and right-side loot ROI in a single WinRT capture (or two mss regions)."""
        mon_w, mon_h = self.monitor_size()
        if self._cam is not None:
            full_img = self.grab_full()
            fh, fw = full_img.shape[:2]
            s_mini = clamp_roi(mini_roi, fw, fh)
            s_loot = clamp_roi(loot_roi, fw, fh)
            mini_img = full_img[s_mini.y : s_mini.y + s_mini.height, s_mini.x : s_mini.x + s_mini.width].copy()
            loot_img = full_img[s_loot.y : s_loot.y + s_loot.height, s_loot.x : s_loot.x + s_loot.width].copy()
            return (mini_img, loot_img, fh)
        mini_img = self.grab_roi(mini_roi)
        loot_img = self.grab_roi(loot_roi)
        return (mini_img, loot_img, mon_h)

    def close(self) -> None:
        if self._cam is not None:
            with self._cam_lock:
                try:
                    self._cam.release()
                except Exception:
                    pass
                self._cam = None
        with self._instances_lock:
            for sct in self._instances:
                try:
                    sct.close()
                except Exception:
                    pass
            self._instances.clear()


def list_monitors() -> list[dict[str, int]]:
    """Return 1-indexed list of physical monitor descriptors (index, left, top, width, height)."""
    ensure_dpi_awareness()
    factory = getattr(mss, "MSS", mss.mss)
    with factory() as sct:
        out: list[dict[str, int]] = []
        for idx, mon in enumerate(sct.monitors[1:], start=1):
            out.append(
                {
                    "index": idx,
                    "left": int(mon["left"]),
                    "top": int(mon["top"]),
                    "width": int(mon["width"]),
                    "height": int(mon["height"]),
                    "is_primary": _is_primary_monitor(mon),
                }
            )
        return out
