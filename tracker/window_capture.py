from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
from dataclasses import dataclass
from datetime import timedelta
import importlib
import sys
import threading
import time
from typing import Any, Callable, cast

import cv2
import numpy as np

from tracker.capture import ensure_dpi_awareness
from tracker.config import RoiRect, clamp_roi

DEFAULT_GAME_PROCESS_NAME = "SilverPalaceClient-Win64-Shipping.exe"

# Win32 常量（仅用于进程快照与窗口元数据读取，不打开游戏进程句柄）
TH32CS_SNAPPROCESS = 0x00000002
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
GW_OWNER = 4
DWMWA_EXTENDED_FRAME_BOUNDS = 9
D3D_DRIVER_TYPE_HARDWARE = 1
D3D11_CREATE_DEVICE_BGRA_SUPPORT = 0x20
D3D11_SDK_VERSION = 7


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_void_p),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


@dataclass(frozen=True)
class GameWindowInfo:
    """目标游戏进程主窗口的物理像素几何与状态信息。"""

    pid: int
    hwnd: int
    title: str
    client_left: int
    client_top: int
    client_width: int
    client_height: int
    frame_left: int
    frame_top: int
    frame_width: int
    frame_height: int
    minimized: bool = False

    @property
    def client_offset_in_frame(self) -> tuple[int, int]:
        """客户区左上角相对于 WGC 捕获窗口帧左上角的偏移量。"""
        return (
            max(0, self.client_left - self.frame_left),
            max(0, self.client_top - self.frame_top),
        )


def _expand_target_exe_names(name: str) -> set[str]:
    """解析目标进程名（支持逗号分隔；若填入 UE 启动器壳名称则同步兼容 -Win64-Shipping.exe）。"""
    targets: set[str] = set()
    for part in name.split(","):
        cleaned = part.strip().lower()
        if not cleaned:
            continue
        if not cleaned.endswith(".exe"):
            cleaned += ".exe"
        targets.add(cleaned)
        if not cleaned.endswith("-win64-shipping.exe"):
            stem = cleaned[:-4]
            targets.add(f"{stem}-win64-shipping.exe")
    return targets


def find_pids_by_exe_name(exe_name: str = DEFAULT_GAME_PROCESS_NAME) -> set[int]:
    """通过 Toolhelp 进程快照按可执行文件名查找 PID，不对目标进程调用 OpenProcess。"""
    if sys.platform != "win32":
        return set()
    targets = _expand_target_exe_names(exe_name)
    if not targets:
        return set()

    kernel32 = ctypes.windll.kernel32
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == INVALID_HANDLE_VALUE:
        return set()

    pids: set[int] = set()
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        ok = kernel32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            if str(entry.szExeFile).lower() in targets:
                pids.add(int(entry.th32ProcessID))
            ok = kernel32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snap)
    return pids


def _get_window_title(hwnd: int) -> str:
    user32 = ctypes.windll.user32
    length = int(user32.GetWindowTextLengthW(wintypes.HWND(hwnd)))
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(wintypes.HWND(hwnd), buf, length + 1)
    return buf.value


def get_window_info(hwnd: int, pid: int | None = None) -> GameWindowInfo | None:
    """读取单个窗口句柄的最新客户区与外框物理坐标，窗口失效时返回 None。"""
    if sys.platform != "win32" or not hwnd:
        return None
    ensure_dpi_awareness()
    user32 = ctypes.windll.user32
    h = wintypes.HWND(hwnd)
    if not user32.IsWindow(h):
        return None

    actual_pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(h, ctypes.byref(actual_pid))
    resolved_pid = int(actual_pid.value)
    if resolved_pid <= 0:
        return None
    if pid is not None and resolved_pid != pid:
        return None

    title = _get_window_title(hwnd)
    minimized = bool(user32.IsIconic(h))
    if minimized:
        return GameWindowInfo(
            pid=resolved_pid,
            hwnd=int(hwnd),
            title=title,
            client_left=0,
            client_top=0,
            client_width=0,
            client_height=0,
            frame_left=0,
            frame_top=0,
            frame_width=0,
            frame_height=0,
            minimized=True,
        )

    crect = wintypes.RECT()
    if not user32.GetClientRect(h, ctypes.byref(crect)):
        return None
    cw = max(0, int(crect.right - crect.left))
    ch = max(0, int(crect.bottom - crect.top))

    pt = wintypes.POINT(0, 0)
    user32.ClientToScreen(h, ctypes.byref(pt))
    c_left, c_top = int(pt.x), int(pt.y)

    # 优先读取 DWM 扩展外框（与 WGC CreateForWindow 捕获的实际像素边界一致）
    frect = wintypes.RECT()
    got_dwm = False
    try:
        hr = ctypes.windll.dwmapi.DwmGetWindowAttribute(
            h,
            wintypes.DWORD(DWMWA_EXTENDED_FRAME_BOUNDS),
            ctypes.byref(frect),
            wintypes.DWORD(ctypes.sizeof(frect)),
        )
        got_dwm = hr == 0 and (frect.right > frect.left) and (frect.bottom > frect.top)
    except Exception:
        got_dwm = False

    if not got_dwm:
        user32.GetWindowRect(h, ctypes.byref(frect))

    f_left, f_top = int(frect.left), int(frect.top)
    fw = max(cw, int(frect.right - frect.left))
    fh = max(ch, int(frect.bottom - frect.top))

    return GameWindowInfo(
        pid=resolved_pid,
        hwnd=int(hwnd),
        title=title,
        client_left=c_left,
        client_top=c_top,
        client_width=cw,
        client_height=ch,
        frame_left=f_left,
        frame_top=f_top,
        frame_width=fw,
        frame_height=fh,
        minimized=False,
    )


def find_game_window(
    process_name: str = DEFAULT_GAME_PROCESS_NAME,
    min_width: int = 200,
    min_height: int = 150,
) -> GameWindowInfo | None:
    """按进程名定位游戏主顶层窗口（优先最大可见客户区，若已最小化也保留识别）。"""
    if sys.platform != "win32":
        return None
    ensure_dpi_awareness()
    pids = find_pids_by_exe_name(process_name)
    if not pids:
        return None

    user32 = ctypes.windll.user32
    visible_candidates: list[GameWindowInfo] = []
    minimized_candidates: list[GameWindowInfo] = []

    enum_proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _cb(hwnd_val: int, _lparam: int) -> bool:
        h = wintypes.HWND(hwnd_val)
        pid_val = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(h, ctypes.byref(pid_val))
        if int(pid_val.value) not in pids:
            return True
        if not user32.IsWindowVisible(h):
            return True
        # 过滤附属弹窗/浮层，只关注主顶层窗口
        if user32.GetWindow(h, GW_OWNER):
            return True
        info = get_window_info(int(hwnd_val), pid=int(pid_val.value))
        if info is None:
            return True
        if info.minimized:
            minimized_candidates.append(info)
        elif info.client_width >= min_width and info.client_height >= min_height:
            visible_candidates.append(info)
        return True

    user32.EnumWindows(enum_proc_type(_cb), 0)

    if visible_candidates:
        visible_candidates.sort(key=lambda w: w.client_width * w.client_height, reverse=True)
        return visible_candidates[0]
    if minimized_candidates:
        minimized_candidates.sort(key=lambda w: len(w.title), reverse=True)
        return minimized_candidates[0]
    return None


class WinRTWindowSession:
    """基于 WinRT Windows.Graphics.Capture (CreateForWindow) 的单窗口后台采集会话。"""

    def __init__(self, hwnd: int, min_update_interval_ms: int = 100) -> None:
        if sys.platform != "win32":
            raise RuntimeError("WinRT 窗口采集仅支持 Windows")
        ensure_dpi_awareness()
        self.hwnd = int(hwnd)
        self._closed = False
        self._lock = threading.Lock()
        self._frame_arrived = threading.Event()
        self._frame_token: Any = None
        self._frame_handler: Any = None
        self._last_bgr: np.ndarray | None = None

        self._device: Any = None
        self._context: Any = None
        self._im_context: Any = None
        self._multithread: Any = None
        self._staging_tex: Any = None
        self._staging_surf: Any = None
        self._staging_size: tuple[int, int] = (0, 0)

        self._winrt_device: Any = None
        self._capture_item: Any = None
        self._frame_pool: Any = None
        self._session: Any = None
        self._pixel_format: Any = None
        self._get_dxgi_surface_from_object: Callable[[Any], int] | None = None
        self._pool_size: tuple[int, int] = (0, 0)

        self._init_d3d11_and_wgc(min_update_interval_ms)

    def _init_d3d11_and_wgc(self, min_update_interval_ms: int) -> None:
        import comtypes
        from dxcam._libs.d3d11 import (
            D3D_FEATURE_LEVEL_10_0,
            D3D_FEATURE_LEVEL_10_1,
            D3D_FEATURE_LEVEL_11_0,
            ID3D11Device,
            ID3D11DeviceContext,
            ID3D11Multithread,
        )
        from dxcam._libs.dxgi import IDXGIDevice

        capture_mod = importlib.import_module("winrt.windows.graphics.capture")
        interop_mod = importlib.import_module("winrt.windows.graphics.capture.interop")
        directx_mod = importlib.import_module("winrt.windows.graphics.directx")
        d3d11_interop = importlib.import_module("winrt.windows.graphics.directx.direct3d11.interop")

        feature_levels = (ctypes.c_uint * 3)(
            D3D_FEATURE_LEVEL_11_0,
            D3D_FEATURE_LEVEL_10_1,
            D3D_FEATURE_LEVEL_10_0,
        )
        device = ctypes.POINTER(ID3D11Device)()
        context = ctypes.POINTER(ID3D11DeviceContext)()
        im_context = ctypes.POINTER(ID3D11DeviceContext)()

        hr = ctypes.windll.d3d11.D3D11CreateDevice(
            None,
            D3D_DRIVER_TYPE_HARDWARE,
            None,
            D3D11_CREATE_DEVICE_BGRA_SUPPORT,
            ctypes.byref(feature_levels),
            len(feature_levels),
            D3D11_SDK_VERSION,
            ctypes.byref(device),
            None,
            ctypes.byref(context),
        )
        if hr != 0 or not device:
            raise RuntimeError(f"创建 D3D11 设备失败 (HRESULT=0x{hr & 0xFFFFFFFF:08X})")

        cast(Any, device).GetImmediateContext(ctypes.byref(im_context))
        self._device = device
        self._context = context
        self._im_context = im_context

        try:
            mt = cast(Any, im_context).QueryInterface(ID3D11Multithread)
            mt.SetMultithreadProtected(True)
            self._multithread = mt
        except (comtypes.COMError, Exception):
            self._multithread = None

        dxgi_dev = cast(Any, device).QueryInterface(IDXGIDevice)
        dxgi_ptr = ctypes.cast(dxgi_dev, ctypes.c_void_p).value
        if not dxgi_ptr:
            raise RuntimeError("获取 IDXGIDevice 指针失败")

        self._winrt_device = d3d11_interop.create_direct3d11_device_from_dxgi_device(dxgi_ptr)
        self._get_dxgi_surface_from_object = d3d11_interop.get_dxgi_surface_from_object
        self._pixel_format = directx_mod.DirectXPixelFormat.B8_G8_R8_A8_UINT_NORMALIZED

        self._capture_item = interop_mod.create_for_window(self.hwnd)
        item_size = self._capture_item.size
        self._pool_size = (int(item_size.width), int(item_size.height))

        self._frame_pool = capture_mod.Direct3D11CaptureFramePool.create_free_threaded(
            self._winrt_device,
            self._pixel_format,
            2,
            item_size,
        )
        self._session = self._frame_pool.create_capture_session(self._capture_item)

        # 关闭黄色捕获边框与鼠标光标，并限制 DWM 推送间隔以节省资源
        try:
            self._session.is_border_required = False
        except Exception:
            pass
        try:
            self._session.is_cursor_capture_enabled = False
        except Exception:
            pass
        if min_update_interval_ms > 0:
            try:
                self._session.min_update_interval = timedelta(milliseconds=min_update_interval_ms)
            except Exception:
                pass

        self._frame_handler = self._on_frame_arrived
        try:
            self._frame_token = self._frame_pool.add_frame_arrived(self._frame_handler)
        except Exception:
            self._frame_token = None

        self._session.start_capture()

    def _on_frame_arrived(self, _sender: Any, _args: Any) -> None:
        self._frame_arrived.set()

    def _ensure_staging(self, width: int, height: int) -> None:
        if self._staging_tex is not None and self._staging_size == (width, height):
            return
        self._release_staging()
        from dxcam._libs.d3d11 import (
            D3D11_CPU_ACCESS_READ,
            D3D11_TEXTURE2D_DESC,
            D3D11_USAGE_STAGING,
            DXGI_FORMAT_B8G8R8A8_UNORM,
            ID3D11Texture2D,
        )
        from dxcam._libs.dxgi import IDXGISurface

        desc = D3D11_TEXTURE2D_DESC()
        desc.Width = int(width)
        desc.Height = int(height)
        desc.MipLevels = 1
        desc.ArraySize = 1
        desc.Format = DXGI_FORMAT_B8G8R8A8_UNORM
        desc.SampleDesc.Count = 1
        desc.SampleDesc.Quality = 0
        desc.Usage = D3D11_USAGE_STAGING
        desc.BindFlags = 0
        desc.CPUAccessFlags = D3D11_CPU_ACCESS_READ
        desc.MiscFlags = 0

        tex = ctypes.POINTER(ID3D11Texture2D)()
        cast(Any, self._device).CreateTexture2D(ctypes.byref(desc), None, ctypes.byref(tex))
        surf = cast(Any, tex).QueryInterface(IDXGISurface)
        self._staging_tex = tex
        self._staging_surf = surf
        self._staging_size = (int(width), int(height))

    def _release_staging(self) -> None:
        if self._staging_tex is not None:
            try:
                self._staging_tex.Release()
            except Exception:
                pass
        self._staging_tex = None
        self._staging_surf = None
        self._staging_size = (0, 0)

    def _drain_latest_frame(self) -> Any | None:
        if self._frame_pool is None:
            return None
        latest = None
        while True:
            try:
                frm = self._frame_pool.try_get_next_frame()
            except Exception:
                if latest is not None:
                    self._safe_close(latest)
                return None
            if frm is None:
                break
            if latest is not None:
                self._safe_close(latest)
            latest = frm
        return latest

    @staticmethod
    def _safe_close(obj: Any) -> None:
        if obj is None:
            return
        fn = getattr(obj, "close", None)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass

    def grab_bgr(self, wait_seconds: float = 0.04) -> np.ndarray | None:
        """读取最新窗口画面为 BGR 数组；若画面未更新则复用上一帧缓存。"""
        with self._lock:
            if self._closed or self._frame_pool is None:
                return None

            frame = self._drain_latest_frame()
            if frame is None and self._last_bgr is None and wait_seconds > 0:
                # 首次挂载窗口时短暂等待 DWM 推入首帧
                deadline = time.monotonic() + wait_seconds
                while frame is None and time.monotonic() < deadline:
                    rem = max(0.005, deadline - time.monotonic())
                    self._frame_arrived.wait(timeout=min(0.05, rem))
                    self._frame_arrived.clear()
                    frame = self._drain_latest_frame()

            if frame is None:
                return self._last_bgr

            self._frame_arrived.clear()
            try:
                csize = frame.content_size
                fw, fh = int(csize.width), int(csize.height)
                if fw <= 0 or fh <= 0:
                    return self._last_bgr

                if (fw, fh) != self._pool_size:
                    # 窗口尺寸变更时重建帧池并跳过本次旧帧
                    self._frame_pool.recreate(self._winrt_device, self._pixel_format, 2, csize)
                    self._pool_size = (fw, fh)
                    self._release_staging()
                    return self._last_bgr

                assert self._get_dxgi_surface_from_object is not None
                surf_ptr = self._get_dxgi_surface_from_object(frame.surface)
                if not surf_ptr:
                    return self._last_bgr

                from dxcam._libs.d3d11 import ID3D11Texture2D
                from dxcam._libs.dxgi import DXGI_MAPPED_RECT, IDXGISurface

                src_surf = ctypes.cast(surf_ptr, ctypes.POINTER(IDXGISurface))
                src_tex = cast(Any, src_surf).QueryInterface(ID3D11Texture2D)

                self._ensure_staging(fw, fh)
                assert self._staging_tex is not None and self._staging_surf is not None

                if self._multithread is not None:
                    self._multithread.Enter()
                try:
                    cast(Any, self._im_context).CopyResource(self._staging_tex, src_tex)
                    mapped = DXGI_MAPPED_RECT()
                    self._staging_surf.Map(ctypes.byref(mapped), 1)
                    try:
                        pitch = int(mapped.Pitch)
                        if pitch <= 0 or pitch % 4 != 0:
                            return self._last_bgr
                        pbytes = ctypes.cast(mapped.pBits, ctypes.POINTER(ctypes.c_ubyte))
                        view = np.ctypeslib.as_array(pbytes, shape=(pitch * fh,))
                        bgra = view.reshape((fh, pitch // 4, 4))[:, :fw, :]
                        bgr = cv2.cvtColor(bgra, cv2.COLOR_BGRA2BGR)
                    finally:
                        self._staging_surf.Unmap()
                finally:
                    if self._multithread is not None:
                        self._multithread.Leave()

                self._last_bgr = bgr
                return bgr
            finally:
                self._safe_close(frame)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._frame_pool is not None and self._frame_token is not None:
                try:
                    self._frame_pool.remove_frame_arrived(self._frame_token)
                except Exception:
                    pass
            self._frame_token = None
            self._frame_handler = None
            self._safe_close(self._session)
            self._safe_close(self._frame_pool)
            self._safe_close(self._capture_item)
            self._safe_close(self._winrt_device)
            self._session = None
            self._frame_pool = None
            self._capture_item = None
            self._winrt_device = None
            self._release_staging()
            self._multithread = None
            self._im_context = None
            self._context = None
            self._device = None
            self._last_bgr = None


def crop_client_area(frame_bgr: np.ndarray, info: GameWindowInfo) -> np.ndarray:
    """从 WGC 捕获的整窗帧中精准裁出游戏客户区，去除窗口标题栏与阴影边。"""
    fh, fw = frame_bgr.shape[:2]
    cw, ch = info.client_width, info.client_height
    if cw <= 0 or ch <= 0:
        return frame_bgr
    if fw == cw and fh == ch:
        return frame_bgr
    ox, oy = info.client_offset_in_frame
    x0 = max(0, min(ox, fw - 1))
    y0 = max(0, min(oy, fh - 1))
    x1 = min(fw, x0 + cw)
    y1 = min(fh, y0 + ch)
    if x1 - x0 < 32 or y1 - y0 < 32:
        return frame_bgr
    return frame_bgr[y0:y1, x0:x1].copy()


class GameWindowCapturer:
    """仅监听指定游戏进程窗口并执行 WinRT 后台窗口采集，游戏未启动时不采集桌面。"""

    def __init__(
        self,
        process_name: str = DEFAULT_GAME_PROCESS_NAME,
        probe_interval_sec: float = 1.0,
        window_finder: Callable[[str], GameWindowInfo | None] | None = None,
        window_refresher: Callable[[int, int | None], GameWindowInfo | None] | None = None,
        session_factory: Callable[[int], Any] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.process_name = process_name.strip() or DEFAULT_GAME_PROCESS_NAME
        self._probe_interval = max(0.2, float(probe_interval_sec))
        self._find_window = window_finder or find_game_window
        self._refresh_window = window_refresher or get_window_info
        self._session_factory = session_factory or (lambda hwnd: WinRTWindowSession(hwnd))
        self._clock = clock or time.monotonic

        self._lock = threading.RLock()
        self._last_probe_ts: float = -1e9
        self._info: GameWindowInfo | None = None
        self._session: Any = None
        self._last_error: str | None = None

    @property
    def backend_name(self) -> str:
        with self._lock:
            if self._session is not None and self._info is not None and not self._info.minimized:
                return "winrt_window"
            if self._info is not None and self._info.minimized:
                return "game_minimized"
            return "waiting_game"

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            info = self._info
            attached = self._session is not None and info is not None and not info.minimized
            return {
                "capture_mode": "game_window",
                "process_name": self.process_name,
                "running": info is not None,
                "attached": attached,
                "minimized": bool(info.minimized) if info is not None else False,
                "hwnd": info.hwnd if info is not None else None,
                "width": info.client_width if (info is not None and not info.minimized) else 0,
                "height": info.client_height if (info is not None and not info.minimized) else 0,
                "title": info.title if info is not None else "",
                "error": self._last_error,
            }

    def _detach_locked(self) -> None:
        if self._session is not None:
            try:
                self._session.close()
            except Exception:
                pass
            self._session = None

    def ensure_attached(self, force_probe: bool = False) -> GameWindowInfo | None:
        """检查当前游戏窗口状态并在发现游戏启动时自动挂载 WGC 窗口会话。"""
        with self._lock:
            # 已有窗口句柄时先快速验证是否仍然存活或最小化
            if self._info is not None:
                refreshed = self._refresh_window(self._info.hwnd, self._info.pid)
                if refreshed is None:
                    self._detach_locked()
                    self._info = None
                    self._last_probe_ts = -1e9
                else:
                    self._info = refreshed
                    if refreshed.minimized:
                        # 窗口最小化时 DWM 停止刷新，挂起采集但不丢弃进程状态
                        return refreshed
                    if self._session is None:
                        try:
                            self._session = self._session_factory(refreshed.hwnd)
                            self._last_error = None
                        except Exception as exc:
                            self._last_error = str(exc)
                            self._detach_locked()
                            return None
                    return refreshed

            now = self._clock()
            if not force_probe and (now - self._last_probe_ts) < self._probe_interval:
                return None
            self._last_probe_ts = now

            found = self._find_window(self.process_name)
            if found is None:
                self._detach_locked()
                self._info = None
                return None

            self._info = found
            if found.minimized:
                return found

            try:
                self._session = self._session_factory(found.hwnd)
                self._last_error = None
            except Exception as exc:
                self._last_error = str(exc)
                self._detach_locked()
                return None
            return found

    def client_size(self) -> tuple[int, int]:
        with self._lock:
            if self._info is not None and not self._info.minimized:
                return (self._info.client_width, self._info.client_height)
            return (0, 0)

    def grab_client_frame(self) -> np.ndarray | None:
        """抓取一帧游戏客户区画面；游戏未运行或最小化时返回 None。"""
        with self._lock:
            info = self.ensure_attached()
            if info is None or info.minimized or self._session is None:
                return None
            try:
                raw = self._session.grab_bgr(wait_seconds=0.35)
            except Exception as exc:
                self._last_error = str(exc)
                self._detach_locked()
                return None
            if raw is None or raw.size == 0:
                return None
            return crop_client_area(raw, info)

    def grab_bundle(
        self,
        custom_roi: RoiRect | None,
        need_big: bool,
        want_loot: bool,
        loot_roi_fn: Callable[[int, int], RoiRect],
        default_roi_fn: Callable[[int, int], RoiRect],
    ) -> tuple[np.ndarray | None, np.ndarray | None, np.ndarray | None, int]:
        """单次抓取游戏窗口客户区并切出小地图 ROI 与奖励提示 ROI。"""
        client_img = self.grab_client_frame()
        if client_img is None or client_img.size == 0:
            return (None, None, None, 0)
        fh, fw = client_img.shape[:2]
        roi = clamp_roi(custom_roi, fw, fh) if custom_roi is not None else default_roi_fn(fw, fh)
        mini_img = client_img[roi.y : roi.y + roi.height, roi.x : roi.x + roi.width].copy()
        loot_img: np.ndarray | None = None
        if want_loot:
            lr = clamp_roi(loot_roi_fn(fw, fh), fw, fh)
            loot_img = client_img[lr.y : lr.y + lr.height, lr.x : lr.x + lr.width].copy()
        return (client_img if need_big else None, mini_img, loot_img, fh)

    def close(self) -> None:
        with self._lock:
            self._detach_locked()
            self._info = None
