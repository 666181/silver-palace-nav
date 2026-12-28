from __future__ import annotations

import argparse
import asyncio
from concurrent.futures import Future, ThreadPoolExecutor
import hmac
import json
import mimetypes
import os
import re
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

import cv2
import numpy as np
from aiohttp import WSMsgType, web

from tracker.auto_mark import AutoChestMarker, AutoMarkEvent, default_loot_roi
from tracker.bigmap_matcher import BigMapMatcher
from tracker.capture import ScreenCapturer, list_monitors
from tracker.config import (
    AppConfig,
    RoiRect,
    default_minimap_roi,
    ensure_lan_token,
    load_config,
    save_config,
)
from tracker.lan_utils import (
    detect_lan_ipv4_candidates,
    generate_lan_token,
    generate_pair_code,
    is_loopback_ip,
    render_qr_svg,
    render_qr_terminal,
)
from tracker.map_assets import load_map_assets
from tracker.minimap_tracker import MinimapTracker
from tracker.mobile_assets import AssetSyncResult, MobileAssetManager
from tracker.progress_store import ProgressStore, ProgressValidationError
from tracker.state_machine import NavStateMachine

STATIC_DIR = Path(__file__).parent / "static"
EXTENSION_DIR = Path(__file__).resolve().parent.parent / "extension"
COOKIE_NAME = "sp_nav_token"

ALLOWED_COMMANDS = frozenset({"lock_bigmap", "toggle_pause", "recalibrate_scale"})
LAN_ALLOWED_COMMANDS = frozenset({"lock_bigmap", "toggle_pause"})

TRACKER_TASK_KEY: web.AppKey[asyncio.Task[None]] = web.AppKey("tracker_task", asyncio.Task)
BROADCAST_PROGRESS_KEY: web.AppKey[Callable[[], Any]] = web.AppKey("broadcast_progress", object)
BROADCAST_ASSETS_KEY: web.AppKey[Callable[[list[str], str], Any]] = web.AppKey("broadcast_assets", object)
DISCONNECT_LAN_KEY: web.AppKey[Callable[[], Any]] = web.AppKey("disconnect_lan", object)
CLIENT_COUNTS_KEY: web.AppKey[Callable[[], tuple[int, int]]] = web.AppKey("client_counts", object)
LATEST_FRAME_KEY: web.AppKey[dict[str, Any]] = web.AppKey("latest_frame", dict)


class LanAuthManager:
    """Two-tier LAN credential manager: persisted 16-char lan_token + ephemeral 6-digit pair_code."""

    MAX_IP_FAILS = 5
    LOCKOUT_SECONDS = 60.0
    MAX_GLOBAL_FAILS = 10

    def __init__(self, lan_token: str, clock: Callable[[], float] | None = None) -> None:
        self._lock = threading.Lock()
        self._lan_token = lan_token
        self._pair_code = generate_pair_code()
        self._clock = clock or time.monotonic
        self._ip_failures: dict[str, int] = {}
        self._ip_lockout_until: dict[str, float] = {}
        self._global_failures = 0

    @property
    def lan_token(self) -> str:
        with self._lock:
            return self._lan_token

    @property
    def pair_code(self) -> str:
        with self._lock:
            return self._pair_code

    def verify_token(self, candidate: str | None) -> bool:
        if not candidate:
            return False
        with self._lock:
            return hmac.compare_digest(candidate.strip(), self._lan_token)

    def attempt_pair(self, code: str | None, remote_ip: str) -> tuple[bool, int, str]:
        """Validate 6-digit pair_code or full lan_token with per-IP & global brute-force protection.

        Returns (ok, http_status, message).
        """
        now = self._clock()
        ip_key = remote_ip or "unknown"
        candidate = (code or "").strip()

        with self._lock:
            until = self._ip_lockout_until.get(ip_key, 0.0)
            if now < until:
                wait_s = max(1, int(round(until - now)))
                return (False, 429, f"尝试次数过多，请 {wait_s} 秒后再试")

            if candidate and (
                hmac.compare_digest(candidate, self._pair_code)
                or hmac.compare_digest(candidate, self._lan_token)
            ):
                self._ip_failures.pop(ip_key, None)
                self._ip_lockout_until.pop(ip_key, None)
                return (True, 200, "ok")

            fails = self._ip_failures.get(ip_key, 0) + 1
            self._ip_failures[ip_key] = fails
            self._global_failures += 1

            if self._global_failures >= self.MAX_GLOBAL_FAILS:
                self._pair_code = generate_pair_code()
                self._global_failures = 0

            if fails >= self.MAX_IP_FAILS:
                self._ip_lockout_until[ip_key] = now + self.LOCKOUT_SECONDS
                self._ip_failures[ip_key] = 0
                return (False, 429, "连续输错 5 次，已临时锁定 60 秒")

            left = self.MAX_IP_FAILS - fails
            return (False, 401, f"配对码不正确（还可重试 {left} 次）")

    def regenerate_pair_code(self) -> str:
        """Generate a fresh ephemeral 6-digit pair code when LAN mode is enabled."""
        with self._lock:
            self._pair_code = generate_pair_code()
            self._ip_failures.clear()
            self._ip_lockout_until.clear()
            self._global_failures = 0
            return self._pair_code

    def rotate(self) -> tuple[str, str]:
        """Rotate both lan_token and ephemeral pair_code, clearing rate-limit counters."""
        with self._lock:
            self._lan_token = generate_lan_token()
            self._pair_code = generate_pair_code()
            self._ip_failures.clear()
            self._ip_lockout_until.clear()
            self._global_failures = 0
            return (self._lan_token, self._pair_code)


def _is_allowed_origin(request: web.Request, port: int, is_loopback: bool) -> bool:
    origin = request.headers.get("Origin")
    if not origin:
        return True  # Non-browser CLI / local test client
    cleaned = origin.rstrip("/")
    if is_loopback:
        allowed = {
            "https://gucia-library.pages.dev",
            f"http://127.0.0.1:{port}",
            f"http://localhost:{port}",
            f"http://[::1]:{port}",
        }
    else:
        allowed = set()
        if request.host:
            allowed.add(f"http://{request.host}".rstrip("/"))
            allowed.add(f"https://{request.host}".rstrip("/"))
    return cleaned in allowed


def _extract_request_token(request: web.Request) -> str | None:
    tok = request.cookies.get(COOKIE_NAME)
    if tok:
        return tok
    auth_hdr = request.headers.get("Authorization", "")
    if auth_hdr.lower().startswith("bearer "):
        return auth_hdr[7:].strip()
    qtok = request.query.get("token")
    if qtok:
        return qtok.strip()
    return None


def _annotate_minimap_jpeg(minimap_bgr: np.ndarray) -> bytes:
    vis = minimap_bgr.copy()
    h, w = vis.shape[:2]
    cx, cy = w // 2, h // 2
    r = min(w, h) // 2
    cv2.circle(vis, (cx, cy), int(r * 0.78), (80, 210, 255), 1, cv2.LINE_AA)
    cv2.circle(vis, (cx, cy), int(r * 0.22), (80, 210, 255), 1, cv2.LINE_AA)
    ok, buf = cv2.imencode(".jpg", vis, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
    return buf.tobytes() if ok else b""


def create_app(
    state_machine: NavStateMachine,
    config: AppConfig | None = None,
    frame_provider: Any = None,
    map_webp_path: Path | None = None,
    progress_store: ProgressStore | None = None,
    asset_manager: MobileAssetManager | None = None,
    auth_manager: LanAuthManager | None = None,
    loopback_checker: Callable[[web.Request], bool] | None = None,
    remote_ip_getter: Callable[[web.Request], str] | None = None,
    on_progress_change: Callable[[], None] | None = None,
    on_refresh_assets: Callable[[], AssetSyncResult] | None = None,
    on_rotate_lan: Callable[[], tuple[str, str]] | None = None,
    lan_status_getter: Callable[[], dict[str, Any]] | None = None,
    control_state_getter: Callable[[], dict[str, Any]] | None = None,
    on_toggle_lan: Callable[[bool, str], dict[str, Any]] | None = None,
    on_switch_monitor: Callable[[int], None] | None = None,
    on_select_roi: Callable[[], None] | None = None,
    on_open_data_dir: Callable[[], None] | None = None,
    on_control_clients_empty: Callable[[], None] | None = None,
    auto_marker: AutoChestMarker | None = None,
    on_toggle_auto_mark: Callable[[bool], dict[str, Any]] | None = None,
    on_set_language: Callable[[str], str] | None = None,
    on_set_performance: Callable[[str], float] | None = None,
) -> web.Application:
    app = web.Application()
    # Map WebSocket -> is_loopback
    ws_clients: dict[web.WebSocketResponse, bool] = {}
    control_clients: set[web.WebSocketResponse] = set()
    control_shutdown_task: dict[str, asyncio.Task[None] | None] = {"task": None}
    latest_frame: dict[str, Any] = {"bgr": None}
    cfg = config or AppConfig()
    worker_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sp-nav-cv")
    last_sent_sig: dict[str, tuple[Any, ...]] = {"sig": ()}
    last_sent_time: dict[str, float] = {"t": 0.0}

    def _is_loopback(request: web.Request) -> bool:
        if loopback_checker is not None:
            return bool(loopback_checker(request))
        return is_loopback_ip(request.remote)

    def _remote_ip(request: web.Request) -> str:
        if remote_ip_getter is not None:
            return str(remote_ip_getter(request))
        return str(request.remote or "")

    def _is_lan_authenticated(request: web.Request) -> bool:
        if _is_loopback(request):
            return True
        if auth_manager is None:
            return False
        return auth_manager.verify_token(_extract_request_token(request))

    def _surface_ids() -> set[str] | None:
        if asset_manager is None:
            return None
        _, surface = asset_manager.get_marker_sets()
        return surface if surface else None

    def _all_known_ids() -> set[str] | None:
        if asset_manager is None:
            return None
        all_ids, _ = asset_manager.get_marker_sets()
        return all_ids if all_ids else None

    async def _broadcast_raw(payload: str) -> None:
        stale: list[web.WebSocketResponse] = []
        for ws in list(ws_clients.keys()):
            if ws.closed:
                stale.append(ws)
                continue
            try:
                await ws.send_str(payload)
            except Exception:
                stale.append(ws)
        for ws in stale:
            ws_clients.pop(ws, None)

    async def broadcast_pose(force: bool = False) -> None:
        if not ws_clients:
            return
        pose = state_machine.last_pose
        sig = (pose.state, round(pose.x, 1), round(pose.y, 1), round(pose.heading, 0))
        now_m = time.monotonic()
        if not force and sig == last_sent_sig["sig"] and (now_m - last_sent_time["t"] < 1.0):
            return
        last_sent_sig["sig"] = sig
        last_sent_time["t"] = now_m
        payload = json.dumps(pose.to_dict(), ensure_ascii=False)
        await _broadcast_raw(payload)

    async def broadcast_progress(origin_client_id: str | None = None) -> None:
        if progress_store is None:
            return
        snap = progress_store.get_snapshot(surface_ids=_surface_ids())
        msg = {
            "type": "progress_sync",
            "collected": snap["collected"],
            "notes": snap["notes"],
            "surface_collected_count": snap["surface_collected_count"],
            "surface_total": snap["surface_total"],
            "updated_at": snap["updated_at"],
            "initialized": snap["initialized"],
            "origin_client_id": origin_client_id,
        }
        await _broadcast_raw(json.dumps(msg, ensure_ascii=False))
        if on_progress_change is not None:
            try:
                on_progress_change()
            except Exception:
                pass

    async def broadcast_assets_updated(files: list[str], version: str = "") -> None:
        msg = {
            "type": "assets_updated",
            "files": list(files),
            "version": version,
        }
        await _broadcast_raw(json.dumps(msg, ensure_ascii=False))

    async def broadcast_auto_mark(event: AutoMarkEvent | dict[str, Any]) -> None:
        payload = event.to_dict() if isinstance(event, AutoMarkEvent) else dict(event)
        payload["type"] = "auto_mark"
        await _broadcast_raw(json.dumps(payload, ensure_ascii=False))

    async def disconnect_lan_websockets() -> None:
        for ws, is_lb in list(ws_clients.items()):
            if not is_lb:
                ws_clients.pop(ws, None)
                try:
                    await ws.close(code=4001, message=b"LAN credentials rotated")
                except Exception:
                    pass

    def client_counts() -> tuple[int, int]:
        lb = sum(1 for is_lb in ws_clients.values() if is_lb)
        lan = sum(1 for is_lb in ws_clients.values() if not is_lb)
        return (lb, lan)

    app[BROADCAST_PROGRESS_KEY] = broadcast_progress
    app[BROADCAST_ASSETS_KEY] = broadcast_assets_updated
    app[DISCONNECT_LAN_KEY] = disconnect_lan_websockets
    app[CLIENT_COUNTS_KEY] = client_counts
    app[LATEST_FRAME_KEY] = latest_frame

    async def handle_ws(request: web.Request) -> web.StreamResponse:
        is_lb = _is_loopback(request)
        if not _is_allowed_origin(request, cfg.port, is_lb):
            return web.Response(status=403, text="Forbidden origin")
        if not is_lb and not _is_lan_authenticated(request):
            return web.Response(status=401, text="Unauthorized")

        ws = web.WebSocketResponse(heartbeat=20.0)
        await ws.prepare(request)
        ws_clients[ws] = is_lb
        try:
            await ws.send_str(json.dumps(state_machine.last_pose.to_dict(), ensure_ascii=False))
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                try:
                    data = json.loads(msg.data)
                except json.JSONDecodeError:
                    continue
                if isinstance(data, dict) and data.get("type") == "command":
                    action = str(data.get("action", ""))
                    allowed_set = ALLOWED_COMMANDS if is_lb else LAN_ALLOWED_COMMANDS
                    if action in allowed_set:
                        state_machine.handle_command(action)
                        await broadcast_pose(force=True)
        finally:
            ws_clients.pop(ws, None)
        return ws

    async def handle_debug(request: web.Request) -> web.Response:
        if not _is_loopback(request):
            return web.Response(status=403, text="Loopback only")
        html = (STATIC_DIR / "debug.html").read_text(encoding="utf-8")
        return web.Response(text=html, content_type="text/html", charset="utf-8")

    async def handle_app_page(request: web.Request) -> web.Response:
        if not _is_loopback(request):
            return web.Response(status=403, text="Loopback only")
        html = (STATIC_DIR / "app.html").read_text(encoding="utf-8")
        return web.Response(
            text=html,
            content_type="text/html",
            charset="utf-8",
            headers={"Cache-Control": "no-cache"},
        )

    async def handle_static_ui_asset(request: web.Request) -> web.StreamResponse:
        fname = request.match_info.get("filename", "")
        if fname != "i18n.js" and not _is_loopback(request):
            return web.Response(status=403, text="Loopback only")
        allowed = {
            "app.css": "text/css; charset=utf-8",
            "app.js": "application/javascript; charset=utf-8",
            "i18n.js": "application/javascript; charset=utf-8",
        }
        ctype = allowed.get(fname)
        fpath = STATIC_DIR / fname
        if not ctype or not fpath.exists():
            return web.Response(status=404, text="Not found")
        return web.FileResponse(path=fpath, headers={"Content-Type": ctype, "Cache-Control": "no-cache"})

    control_qr_cache: dict[str, str] = {}

    def _build_control_payload() -> dict[str, Any]:
        if control_state_getter is not None:
            st = dict(control_state_getter())
        else:
            lb_n, lan_n = client_counts()
            surf_ids = _surface_ids()
            prog = progress_store.get_snapshot(surface_ids=surf_ids) if progress_store else {}
            lan = lan_status_getter() if lan_status_getter else {"enabled": False}
            st = {
                "ready": True,
                "pose": state_machine.last_pose.to_dict(),
                "scale": round(state_machine.scale, 3) if state_machine.scale else None,
                "backend": "ready",
                "clients_loopback": lb_n,
                "clients_lan": lan_n,
                "surface_collected_count": prog.get("surface_collected_count", 0),
                "surface_total": len(surf_ids) if surf_ids else 0,
                "total_collected": prog.get("total_collected", 0),
                "sync_status": "已就绪",
                "lan": lan,
                "monitors": [],
                "monitor_index": cfg.monitor_index,
                "lan_ips": detect_lan_ipv4_candidates() or ["127.0.0.1"],
            }
        st["performance_mode"] = cfg.performance_mode
        st["track_hz"] = cfg.track_hz
        st["backup_warning"] = progress_store.backup_warning if progress_store else ""
        st["recovered_backup"] = progress_store.recovered_backup if progress_store else None
        st.pop("mini_bgr", None)
        lan = st.get("lan") or {}
        if lan.get("enabled") and lan.get("pair_url"):
            url = str(lan["pair_url"])
            if control_qr_cache.get("key") != url:
                control_qr_cache.clear()
                control_qr_cache.update(key=url, svg=render_qr_svg(url, scale=5, border=2))
            st["qr_svg"] = control_qr_cache["svg"]
        else:
            control_qr_cache.clear()
        st["type"] = "control_state"
        return st

    async def handle_ws_control(request: web.Request) -> web.StreamResponse:
        if not _is_loopback(request):
            return web.Response(status=403, text="Loopback only")
        if not _is_allowed_origin(request, cfg.port, True):
            return web.Response(status=403, text="Forbidden origin")
        ws = web.WebSocketResponse(heartbeat=15.0)
        await ws.prepare(request)
        if control_shutdown_task["task"] is not None:
            control_shutdown_task["task"].cancel()
            control_shutdown_task["task"] = None
        control_clients.add(ws)

        async def _pusher() -> None:
            try:
                while not ws.closed:
                    await ws.send_str(json.dumps(_build_control_payload(), ensure_ascii=False))
                    await asyncio.sleep(0.5)
            except asyncio.CancelledError:
                return
            except Exception:
                return

        push_task = asyncio.create_task(_pusher())
        try:
            async for _msg in ws:
                pass
        finally:
            push_task.cancel()
            control_clients.discard(ws)
            if not control_clients and on_control_clients_empty is not None:
                async def _delayed_exit() -> None:
                    try:
                        await asyncio.sleep(2.5)
                        if not control_clients:
                            on_control_clients_empty()
                    except asyncio.CancelledError:
                        return
                control_shutdown_task["task"] = asyncio.create_task(_delayed_exit())
        return ws

    async def handle_ui_lan(request: web.Request) -> web.Response:
        if not _is_loopback(request) or not _is_allowed_origin(request, cfg.port, True):
            return web.json_response({"ok": False, "error": "Loopback only"}, status=403)
        if on_toggle_lan is None:
            return web.json_response({"ok": False, "error": "LAN toggle unavailable in CLI mode"}, status=400)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "invalid json"}, status=400)
        enabled = bool(body.get("enabled", False)) if isinstance(body, dict) else False
        ip = str(body.get("ip", "")).strip() if isinstance(body, dict) else ""
        try:
            res = on_toggle_lan(enabled, ip)
            lan = await res if asyncio.iscoroutine(res) else res
            qr_svg = render_qr_svg(str(lan["pair_url"]), scale=5, border=2) if lan.get("enabled") and lan.get("pair_url") else ""
            return web.json_response({"ok": True, "lan": lan, "qr_svg": qr_svg})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def handle_ui_open_map(request: web.Request) -> web.Response:
        if not _is_loopback(request) or not _is_allowed_origin(request, cfg.port, True):
            return web.json_response({"ok": False, "error": "Loopback only"}, status=403)
        webbrowser.open(f"http://127.0.0.1:{cfg.port}/gucia/")
        return web.json_response({"ok": True})

    async def handle_ui_open_debug(request: web.Request) -> web.Response:
        if not _is_loopback(request) or not _is_allowed_origin(request, cfg.port, True):
            return web.json_response({"ok": False, "error": "Loopback only"}, status=403)
        webbrowser.open(f"http://127.0.0.1:{cfg.port}/debug")
        return web.json_response({"ok": True})

    async def handle_ui_open_data_dir(request: web.Request) -> web.Response:
        if not _is_loopback(request) or not _is_allowed_origin(request, cfg.port, True):
            return web.json_response({"ok": False, "error": "Loopback only"}, status=403)
        if on_open_data_dir is not None:
            on_open_data_dir()
        return web.json_response({"ok": True})

    async def handle_ui_select_roi(request: web.Request) -> web.Response:
        if not _is_loopback(request) or not _is_allowed_origin(request, cfg.port, True):
            return web.json_response({"ok": False, "error": "Loopback only"}, status=403)
        if on_select_roi is not None:
            on_select_roi()
        return web.json_response({"ok": True})

    async def handle_ui_switch_monitor(request: web.Request) -> web.Response:
        if not _is_loopback(request) or not _is_allowed_origin(request, cfg.port, True):
            return web.json_response({"ok": False, "error": "Loopback only"}, status=403)
        if on_switch_monitor is None:
            return web.json_response({"ok": False, "error": "monitor switch unavailable"}, status=400)
        try:
            body = await request.json()
            idx = int(body.get("monitor_index", 1))
        except Exception:
            return web.json_response({"ok": False, "error": "invalid monitor_index"}, status=400)
        loop = asyncio.get_running_loop()
        try:
            await loop.run_in_executor(None, on_switch_monitor, idx)
            return web.json_response({"ok": True, "monitor_index": idx})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def handle_ui_auto_mark(request: web.Request) -> web.Response:
        if not _is_loopback(request) or not _is_allowed_origin(request, cfg.port, True):
            return web.json_response({"ok": False, "error": "Loopback only"}, status=403)
        if auto_marker is None and on_toggle_auto_mark is None:
            return web.json_response({"ok": False, "error": "auto-mark unavailable"}, status=400)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "invalid json"}, status=400)
        enabled = bool(body.get("enabled", True)) if isinstance(body, dict) else True
        if on_toggle_auto_mark is not None:
            status = on_toggle_auto_mark(enabled)
        else:
            assert auto_marker is not None
            auto_marker.set_enabled(enabled)
            status = auto_marker.get_status()
        return web.json_response({"ok": True, "auto_mark": status})

    async def handle_ui_language(request: web.Request) -> web.Response:
        if not _is_loopback(request) or not _is_allowed_origin(request, cfg.port, True):
            return web.json_response({"ok": False, "error": "Loopback only"}, status=403)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "invalid json"}, status=400)
        raw_lang = str(body.get("language", "auto")).strip() if isinstance(body, dict) else "auto"
        allowed = {"auto", "zh-CN", "zh-TW", "en", "ja", "ko"}
        lang = raw_lang if raw_lang in allowed else "auto"
        if on_set_language is not None:
            lang = on_set_language(lang)
        else:
            cfg.language = lang
        await _broadcast_raw(json.dumps({"type": "language_sync", "language": lang}, ensure_ascii=False))
        return web.json_response({"ok": True, "language": lang})

    async def handle_ui_performance(request: web.Request) -> web.Response:
        if not _is_loopback(request) or not _is_allowed_origin(request, cfg.port, True):
            return web.json_response({"ok": False, "error": "Loopback only"}, status=403)
        try:
            body = await request.json()
            mode = body.get("mode", "") if isinstance(body, dict) else ""
            if mode not in ("eco", "balanced", "smooth"):
                raise ValueError("Unknown performance mode")
            hz = on_set_performance(mode) if on_set_performance else cfg.set_performance_mode(mode)
        except (ValueError, TypeError, OSError) as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        return web.json_response({"ok": True, "mode": mode, "track_hz": hz})

    auto_mark_revisions: dict[tuple[str,float], tuple[int,int]] = {}

    def _commit_auto_mark(ev: AutoMarkEvent) -> bool:
        if progress_store is None or auto_marker is None:
            return False
        if progress_store.is_collected(ev.marker_id):
            # A manual or other client edit won the race. Never claim it as ours.
            if auto_marker.peek_undo() == ev:
                auto_marker.pop_undo()
            return False
        try:
            progress_store.set_single(ev.marker_id, True, surface_ids=_surface_ids())
        except OSError:
            if auto_marker.peek_undo() == ev:
                auto_marker.pop_undo()
            raise
        auto_mark_revisions[(ev.marker_id,ev.timestamp)] = progress_store.marker_version(ev.marker_id)
        while len(auto_mark_revisions)>25:
            auto_mark_revisions.pop(next(iter(auto_mark_revisions)))
        return True

    async def handle_auto_mark_undo(request: web.Request) -> web.Response:
        is_lb = _is_loopback(request)
        if not _is_allowed_origin(request, cfg.port, is_lb):
            return web.json_response({"ok": False, "error": "forbidden origin"}, status=403)
        if not is_lb and not _is_lan_authenticated(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
        if auto_marker is None or progress_store is None:
            return web.json_response({"ok": False, "error": "auto-mark unavailable"}, status=400)
        ev = auto_marker.peek_undo()
        if ev is None:
            return web.json_response({"ok": False, "error": "没有可撤销的自动标箱记录"}, status=400)
        key = (ev.marker_id,ev.timestamp)
        rev = auto_mark_revisions.get(key)
        try:
            snap = progress_store.set_single_if_version(ev.marker_id,False,rev,_surface_ids()) if rev is not None else None
        except OSError as exc:
            return web.json_response({"ok":False,"error":str(exc)},status=500)
        auto_marker.pop_undo()
        auto_mark_revisions.pop(key,None)
        if snap is None:
            return web.json_response({"ok":False,"error":"该点位在自动标点后已被手动修改，跳过撤销以保护新进度。"},status=409)
        await broadcast_progress()
        await broadcast_auto_mark({"mode": "undone", "marker_id": ev.marker_id, "name": ev.name})
        return web.json_response({"ok": True, "undone": ev.to_dict(), "auto_mark": auto_marker.get_status()})

    async def handle_auto_mark_confirm(request: web.Request) -> web.Response:
        is_lb = _is_loopback(request)
        if not _is_allowed_origin(request, cfg.port, is_lb):
            return web.json_response({"ok": False, "error": "forbidden origin"}, status=403)
        if not is_lb and not _is_lan_authenticated(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
        if auto_marker is None or progress_store is None:
            return web.json_response({"ok": False, "error": "auto-mark unavailable"}, status=400)
        try:
            body = await request.json()
        except Exception:
            body = {}
        mid = str(body.get("marker_id", "")).strip() if isinstance(body, dict) else ""
        ev = auto_marker.confirm_pending(marker_id=mid or None)
        if ev is None:
            return web.json_response({"ok": False, "error": "当前没有待确认的宝箱"}, status=400)
        try:
            committed = _commit_auto_mark(ev)
        except OSError as exc:
            return web.json_response({"ok":False,"error":str(exc)},status=500)
        if not committed:
            return web.json_response({"ok":False,"error":"点位已被手动标记，保留已有进度"},status=409)
        await broadcast_progress()
        await broadcast_auto_mark(ev)
        return web.json_response({"ok": True, "confirmed": ev.to_dict(), "auto_mark": auto_marker.get_status()})

    async def handle_auto_mark_dismiss(request: web.Request) -> web.Response:
        is_lb = _is_loopback(request)
        if not _is_allowed_origin(request, cfg.port, is_lb):
            return web.json_response({"ok": False, "error": "forbidden origin"}, status=403)
        if not is_lb and not _is_lan_authenticated(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
        if auto_marker is None:
            return web.json_response({"ok": False, "error": "auto-mark unavailable"}, status=400)
        try:
            body = await request.json()
        except Exception:
            body = {}
        mid = str(body.get("marker_id", "")).strip() if isinstance(body, dict) else ""
        auto_marker.dismiss_pending(marker_id=mid or None)
        await broadcast_auto_mark({"mode": "dismissed", "marker_id": mid})
        return web.json_response({"ok": True, "auto_mark": auto_marker.get_status()})

    async def handle_map_redirect(request: web.Request) -> web.StreamResponse:
        qs = request.query_string
        target = f"/gucia/?{qs}" if qs else "/gucia/"
        raise web.HTTPFound(target)

    def _inject_nav_overlay(html: str) -> str:
        head_inject = (
            '\n  <meta name="apple-mobile-web-app-capable" content="yes">'
            '\n  <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">'
            '\n  <meta name="apple-mobile-web-app-title" content="白银导航">'
            '\n  <link rel="manifest" href="/mobile/manifest.webmanifest">'
            '\n  <link rel="apple-touch-icon" href="/mobile/icon-192.png">'
            '\n  <link rel="stylesheet" href="/sp-nav/hud.css">'
        )
        hook_inject = (
            '\n  <script src="/sp-nav/nav_core.js"></script>'
            '\n  <script src="/sp-nav/batch_core.js"></script>'
            '\n  <script src="/sp-nav/page_hook.js"></script>'
        )
        bridge_inject = (
            '\n  <script src="/sp-nav/i18n.js"></script>'
            '\n  <script src="/sp-nav/local_sync_bridge.js"></script>'
            '\n  <script src="/sp-nav/content_bridge.js"></script>'
        )
        if "</head>" in html:
            html = html.replace("</head>", head_inject + "\n</head>", 1)
        else:
            html = head_inject + html

        leaflet_m = re.search(r'<script[^>]+leaflet\.js[^>]*></script>', html, re.IGNORECASE)
        if leaflet_m:
            pos = leaflet_m.end()
            html = html[:pos] + hook_inject + html[pos:]
        elif "</body>" in html:
            html = html.replace("</body>", hook_inject + "\n</body>", 1)
        else:
            html += hook_inject

        if "</body>" in html:
            html = html.replace("</body>", bridge_inject + "\n</body>", 1)
        else:
            html += bridge_inject
        return html

    async def handle_gucia_index(request: web.Request) -> web.StreamResponse:
        is_lb = _is_loopback(request)
        set_cookie_token: str | None = None
        if not is_lb and auth_manager is not None:
            qtok = request.query.get("token", "").strip()
            if qtok and auth_manager.verify_token(qtok):
                set_cookie_token = auth_manager.lan_token
            elif not _is_lan_authenticated(request):
                pair_path = STATIC_DIR / "pair.html"
                pair_html = (
                    pair_path.read_text(encoding="utf-8")
                    if pair_path.exists()
                    else "<!doctype html><html><body>Pair required</body></html>"
                )
                return web.Response(
                    text=pair_html,
                    content_type="text/html",
                    charset="utf-8",
                    headers={"Cache-Control": "no-cache"},
                )

        if asset_manager is None:
            return web.Response(status=503, text="Asset manager not configured")
        loop = asyncio.get_running_loop()
        idx_path = await loop.run_in_executor(None, asset_manager.get_or_fetch_gucia_file, "index.html", False)
        if idx_path is None or not idx_path.exists():
            return web.Response(
                status=503,
                text=(f"地图主页暂不可用（{asset_manager.get_homepage_error() or 'UNAVAILABLE'}）。"
                      "请确认电脑能打开 https://gucia-library.pages.dev/，检查网络、代理或证书，恢复后刷新本页即可重试。"
                      "无需重装或删除探索进度。\nMap homepage unavailable; check the network and reload."),
                content_type="text/plain",
                charset="utf-8",
                headers={"Cache-Control": "no-cache"},
            )
        # Verify the critical marker data before emitting a map shell.
        # A failed fetch or unsupported upstream format must fail visibly
        # rather than leaving every connected browser on an endless spinner.
        data_path = await loop.run_in_executor(None, asset_manager.get_or_fetch_gucia_file, "data.js", False)
        if data_path is None or not data_path.exists():
            return web.Response(
                status=503,
                text=("地图标点 data.js 无法下载或格式暂不兼容，地图尚未就绪。"
                      "请在电脑控制台点「检查更新」后刷新；若仍失败，请反馈故障自检。"
                      "已有探索进度不会因此删除。\n"
                      "Map marker data unavailable; check for map updates and retry."),
                content_type="text/plain",
                charset="utf-8",
                headers={"Cache-Control": "no-cache"},
            )
        missing_dependencies = await loop.run_in_executor(None, asset_manager.ensure_gucia_dependencies, idx_path)
        if missing_dependencies:
            return web.Response(
                status=503,
                text=("地图必要资源未能加载：" + ", ".join(missing_dependencies[:6])
                      + "。请检查电脑网络后刷新本页；无需重装或删除探索进度。\\n"
                      "Map scripts/styles unavailable; check the network and reload."),
                content_type="text/plain",
                charset="utf-8",
                headers={"Cache-Control": "no-cache"},
            )
        raw_html = idx_path.read_text(encoding="utf-8", errors="replace")
        injected = _inject_nav_overlay(raw_html)
        resp = web.Response(
            text=injected,
            content_type="text/html",
            charset="utf-8",
            headers={"Cache-Control": "no-cache"},
        )
        if set_cookie_token:
            resp.set_cookie(
                COOKIE_NAME,
                set_cookie_token,
                path="/",
                httponly=True,
                samesite="Lax",
                max_age=2592000,
            )
        return resp

    async def handle_gucia_file(request: web.Request) -> web.StreamResponse:
        if not _is_lan_authenticated(request):
            return web.Response(status=401, text="Unauthorized")
        if asset_manager is None:
            return web.Response(status=404, text="Asset cache not configured")
        subpath = request.match_info.get("subpath", "")
        loop = asyncio.get_running_loop()
        fpath = await loop.run_in_executor(None, asset_manager.get_or_fetch_gucia_file, subpath, False)
        if fpath is None or not fpath.exists():
            return web.Response(status=404, text="Not found")
        ext = fpath.suffix.lower()
        ctype = {
            ".js": "application/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".html": "text/html; charset=utf-8",
            ".svg": "image/svg+xml",
            ".png": "image/png",
            ".webp": "image/webp",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".json": "application/json; charset=utf-8",
            ".woff2": "font/woff2",
            ".woff": "font/woff",
        }.get(ext) or (mimetypes.guess_type(str(fpath))[0] or "application/octet-stream")
        cache_hdr = "no-cache" if ext in (".html", ".js", ".css") else "public, max-age=86400"
        return web.FileResponse(
            path=fpath,
            headers={
                "Content-Type": ctype,
                "Cache-Control": cache_hdr,
            },
        )

    async def handle_sp_nav_asset(request: web.Request) -> web.StreamResponse:
        if not _is_lan_authenticated(request):
            return web.Response(status=401, text="Unauthorized")
        fname = request.match_info.get("filename", "")
        mapping: dict[str, tuple[Path, str]] = {
            "nav_core.js": (EXTENSION_DIR / "nav_core.js", "application/javascript; charset=utf-8"),
            "batch_core.js": (EXTENSION_DIR / "batch_core.js", "application/javascript; charset=utf-8"),
            "page_hook.js": (EXTENSION_DIR / "page_hook.js", "application/javascript; charset=utf-8"),
            "content_bridge.js": (EXTENSION_DIR / "content_bridge.js", "application/javascript; charset=utf-8"),
            "hud.css": (EXTENSION_DIR / "hud.css", "text/css; charset=utf-8"),
            "i18n.js": (STATIC_DIR / "i18n.js", "application/javascript; charset=utf-8"),
            "local_sync_bridge.js": (STATIC_DIR / "local_sync_bridge.js", "application/javascript; charset=utf-8"),
        }
        entry = mapping.get(fname)
        if not entry or not entry[0].exists():
            return web.Response(status=404, text="Not found")
        return web.FileResponse(
            path=entry[0],
            headers={"Content-Type": entry[1], "Cache-Control": "no-cache"},
        )

    async def handle_qr_page(request: web.Request) -> web.Response:
        if not _is_loopback(request):
            return web.Response(status=403, text="Loopback only")
        ips = detect_lan_ipv4_candidates()
        sel_ip = request.query.get("ip", "").strip()
        if not sel_ip or sel_ip not in ips:
            st = lan_status_getter() if lan_status_getter else {}
            sel_ip = str(st.get("lan_ip") or (ips[0] if ips else "127.0.0.1"))
        tok = auth_manager.lan_token if auth_manager else ""
        pair_code = auth_manager.pair_code if auth_manager else "------"
        url = f"http://{sel_ip}:{cfg.port}/gucia/?token={quote(tok)}"
        qr_svg = render_qr_svg(url, scale=6, border=2)

        qr_tpl = STATIC_DIR / "qr.html"
        if qr_tpl.exists():
            html = (
                qr_tpl.read_text(encoding="utf-8")
                .replace("{{QR_SVG}}", qr_svg)
                .replace("{{PAIR_URL}}", url)
                .replace("{{PAIR_CODE}}", pair_code)
                .replace("{{SELECTED_IP}}", sel_ip)
                .replace(
                    "{{IP_OPTIONS_JSON}}",
                    json.dumps(ips or [sel_ip], ensure_ascii=False),
                )
            )
        else:
            html = (
                f"<!doctype html><html lang='zh-CN'><meta charset='utf-8'><body>"
                f"<h2>白银之城 · 手机无线副屏扫码配对</h2>"
                f"<div>{qr_svg}</div>"
                f"<p>链接: <code>{url}</code></p>"
                f"<p>6 位配对码: <strong>{pair_code}</strong></p>"
                f"</body></html>"
            )
        return web.Response(
            text=html,
            content_type="text/html",
            charset="utf-8",
            headers={"Cache-Control": "no-cache"},
        )

    async def handle_manifest(request: web.Request) -> web.Response:
        mf = STATIC_DIR / "manifest.webmanifest"
        if mf.exists():
            body = mf.read_text(encoding="utf-8")
        else:
            body = json.dumps(
                {
                    "name": "白银之城副屏导航",
                    "short_name": "白银导航",
                    "start_url": "/map",
                    "display": "standalone",
                    "background_color": "#0d111a",
                    "theme_color": "#0d111a",
                },
                ensure_ascii=False,
            )
        return web.Response(
            text=body,
            content_type="application/manifest+json",
            charset="utf-8",
        )

    async def handle_mobile_icon(request: web.Request) -> web.StreamResponse:
        for candidate in (
            STATIC_DIR / "icon-192.png",
            EXTENSION_DIR / "icons" / "icon128.png",
        ):
            if candidate.exists():
                return web.FileResponse(path=candidate, headers={"Content-Type": "image/png"})
        return web.Response(status=404, text="Icon not found")

    async def handle_vendor_asset(request: web.Request) -> web.StreamResponse:
        if not _is_lan_authenticated(request):
            return web.Response(status=401, text="Unauthorized")
        fname = request.match_info.get("filename", "")
        content_types = {
            "leaflet.js": "application/javascript; charset=utf-8",
            "leaflet.css": "text/css; charset=utf-8",
            "data.js": "application/javascript; charset=utf-8",
            "nav_core.js": "application/javascript; charset=utf-8",
            "batch_core.js": "application/javascript; charset=utf-8",
        }
        ctype = content_types.get(fname)
        if not ctype:
            return web.Response(status=404, text="Not found")

        if fname in ("leaflet.js", "leaflet.css", "data.js"):
            if asset_manager is None:
                return web.Response(status=404, text="Asset cache not configured")
            fpath = asset_manager.get_asset_path(fname)
            etag = asset_manager.get_etag(fname)
        else:
            fpath = EXTENSION_DIR / fname
            etag = None

        if not fpath.exists():
            return web.Response(status=404, text=f"{fname} not cached yet")

        headers = {
            "Content-Type": ctype,
            "Cache-Control": "no-cache",
        }
        if etag:
            headers["ETag"] = etag
        return web.FileResponse(path=fpath, headers=headers)

    async def handle_pair(request: web.Request) -> web.Response:
        is_lb = _is_loopback(request)
        if not _is_allowed_origin(request, cfg.port, is_lb):
            return web.json_response({"ok": False, "error": "forbidden origin"}, status=403)
        ctype = (request.content_type or "").lower()
        if ctype != "application/json":
            return web.json_response({"ok": False, "error": "application/json required"}, status=415)
        if auth_manager is None:
            return web.json_response({"ok": False, "error": "LAN mode not configured"}, status=400)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "invalid json"}, status=400)
        code = str(body.get("code", "")) if isinstance(body, dict) else ""
        ok, status, msg = auth_manager.attempt_pair(code, _remote_ip(request))
        if not ok:
            return web.json_response({"ok": False, "error": msg}, status=status)
        resp = web.json_response({"ok": True})
        resp.set_cookie(
            COOKIE_NAME,
            auth_manager.lan_token,
            path="/",
            httponly=True,
            samesite="Lax",
            max_age=2592000,
        )
        return resp

    async def handle_logout(request: web.Request) -> web.Response:
        is_lb = _is_loopback(request)
        if not _is_allowed_origin(request, cfg.port, is_lb):
            return web.json_response({"ok": False, "error": "forbidden origin"}, status=403)
        resp = web.json_response({"ok": True})
        resp.del_cookie(COOKIE_NAME, path="/")
        return resp

    async def handle_lan_rotate(request: web.Request) -> web.Response:
        if not _is_loopback(request):
            return web.json_response({"ok": False, "error": "Loopback only"}, status=403)
        if not _is_allowed_origin(request, cfg.port, True):
            return web.json_response({"ok": False, "error": "forbidden origin"}, status=403)
        if on_rotate_lan is not None:
            new_tok, new_code = on_rotate_lan()
        elif auth_manager is not None:
            new_tok, new_code = auth_manager.rotate()
        else:
            return web.json_response({"ok": False, "error": "LAN auth not configured"}, status=400)
        await disconnect_lan_websockets()
        return web.json_response({"ok": True, "lan_token": new_tok, "pair_code": new_code})

    async def handle_assets_refresh(request: web.Request) -> web.Response:
        if not _is_loopback(request):
            return web.json_response({"ok": False, "error": "Loopback only"}, status=403)
        if not _is_allowed_origin(request, cfg.port, True):
            return web.json_response({"ok": False, "error": "forbidden origin"}, status=403)
        if on_refresh_assets is not None:
            loop = asyncio.get_running_loop()
            res = await loop.run_in_executor(None, on_refresh_assets)
        elif asset_manager is not None:
            loop = asyncio.get_running_loop()
            res = await loop.run_in_executor(None, asset_manager.refresh_site_bundle)
            if res.updated_files:
                ver = res.etags.get("data.js") or res.etags.get("map.webp") or str(int(res.checked_at))
                await broadcast_assets_updated(res.updated_files, ver)
        else:
            return web.json_response({"ok": False, "error": "asset manager unavailable"}, status=400)
        return web.json_response(
            {
                "ok": True,
                "updated_files": res.updated_files,
                "offline": res.offline,
                "warning": res.warning,
                "surface_total": len(res.surface_marker_ids),
                "marker_total": len(res.all_marker_ids),
            }
        )

    async def handle_meta(request: web.Request) -> web.Response:
        is_lb = _is_loopback(request)
        if not is_lb and not _is_lan_authenticated(request):
            return web.json_response({"ok": False, "authenticated": False}, status=401)
        lb_n, lan_n = client_counts()
        surf_ids = _surface_ids()
        snap = progress_store.get_snapshot(surface_ids=surf_ids) if progress_store else None
        lan_info = lan_status_getter() if lan_status_getter else {}
        payload: dict[str, Any] = {
            "ok": True,
            "authenticated": True,
            "capabilities": {
                "is_loopback": is_lb,
                "can_import": is_lb,
                "can_clear": is_lb,
                "can_refresh_assets": is_lb,
                "can_recalibrate": is_lb,
                "can_export": True,
            },
            "etags": asset_manager.get_all_etags() if asset_manager else {},
            "surface_total": len(surf_ids) if surf_ids else 0,
            "surface_collected_count": snap["surface_collected_count"] if snap else 0,
            "clients": {"loopback": lb_n, "lan": lan_n, "total": lb_n + lan_n},
            "lan_enabled": bool(lan_info.get("enabled", False)),
            "language": cfg.language,
        }
        if is_lb and auth_manager is not None:
            payload["pair_code"] = auth_manager.pair_code
            payload["lan_ip"] = lan_info.get("lan_ip")
        return web.json_response(payload)

    async def handle_progress_get(request: web.Request) -> web.Response:
        if not _is_lan_authenticated(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
        if progress_store is None:
            return web.json_response({"collected": [], "notes": {}, "surface_collected_count": 0, "surface_total": 0})
        return web.json_response(progress_store.get_snapshot(surface_ids=_surface_ids()))

    async def handle_progress_export(request: web.Request) -> web.Response:
        if not _is_lan_authenticated(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
        if progress_store is None:
            return web.json_response({"ok": False, "error": "progress store unavailable"}, status=500)
        data = progress_store.export_gucia_json(all_known_ids=_all_known_ids())
        return web.Response(
            text=json.dumps(data, indent=2, ensure_ascii=False),
            content_type="application/json",
            charset="utf-8",
            headers={
                "Content-Disposition": 'attachment; filename="silver-palace-progress.json"',
                "Cache-Control": "no-cache",
            },
        )

    async def handle_progress_post(request: web.Request) -> web.Response:
        is_lb = _is_loopback(request)
        if not _is_allowed_origin(request, cfg.port, is_lb):
            return web.json_response({"ok": False, "error": "forbidden origin"}, status=403)
        if not is_lb and not _is_lan_authenticated(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
        if progress_store is None:
            return web.json_response({"ok": False, "error": "progress store unavailable"}, status=500)

        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "invalid json"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "body must be object"}, status=400)

        action = str(body.get("action", "")).strip()
        client_id = str(body.get("client_id", "")).strip() or None
        surf_ids = _surface_ids()

        if action in ("import", "clear") and not is_lb:
            return web.json_response({"ok": False, "error": "仅限电脑本机执行导入或清空操作"}, status=403)

        try:
            if action == "toggle":
                mid = str(body.get("id", "")).strip()
                snap = progress_store.set_single(mid, bool(body.get("collected", False)), surface_ids=surf_ids)
                await broadcast_progress(origin_client_id=client_id)
                return web.json_response({"ok": True, **snap})
            if action == "batch":
                updates = body.get("updates", {})
                notes_updates = body.get("notes_updates")
                if not isinstance(updates, dict):
                    return web.json_response({"ok": False, "error": "updates must be object"}, status=400)
                if notes_updates is not None and not isinstance(notes_updates, dict):
                    return web.json_response({"ok": False, "error": "notes_updates must be object"}, status=400)
                snap = progress_store.apply_batch(
                    updates, surface_ids=surf_ids, notes_updates=notes_updates
                )
                await broadcast_progress(origin_client_id=client_id)
                return web.json_response({"ok": True, **snap})
            if action == "import":
                mode = str(body.get("mode", "merge"))
                summary = progress_store.import_gucia_json(body.get("data"), mode=mode)
                snap = progress_store.get_snapshot(surface_ids=surf_ids)
                await broadcast_progress(origin_client_id=client_id)
                return web.json_response(
                    {
                        "ok": True,
                        "summary": {
                            "mode": summary.mode,
                            "imported_true": summary.imported_true,
                            "total_collected": summary.total_collected,
                            "notes_count": summary.notes_count,
                        },
                        **snap,
                    }
                )
            if action == "clear":
                snap = progress_store.clear_all(surface_ids=surf_ids)
                await broadcast_progress(origin_client_id=client_id)
                return web.json_response({"ok": True, **snap})
        except (ProgressValidationError, OSError) as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

        return web.json_response({"ok": False, "error": f"unknown action: {action}"}, status=400)

    async def handle_state(request: web.Request) -> web.Response:
        if not _is_lan_authenticated(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
        data = state_machine.last_pose.to_dict()
        lb_n, lan_n = client_counts()
        data["clients"] = lb_n + lan_n
        data["clients_loopback"] = lb_n
        data["clients_lan"] = lan_n
        data["scale"] = round(state_machine.scale, 3) if state_machine.scale else None
        return web.json_response(data)

    async def handle_frame(request: web.Request) -> web.Response:
        if not _is_lan_authenticated(request):
            return web.Response(status=401, text="Unauthorized")
        bgr = latest_frame["bgr"]
        if bgr is not None and bgr.size > 0:
            loop = asyncio.get_running_loop()
            jpg = await loop.run_in_executor(worker_pool, _annotate_minimap_jpeg, bgr)
        else:
            placeholder = np.zeros((160, 160, 3), dtype=np.uint8)
            cv2.putText(placeholder, "NO FRAME", (22, 86), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (160, 160, 160), 1)
            ok, buf = cv2.imencode(".jpg", placeholder)
            jpg = buf.tobytes() if ok else b""
        return web.Response(body=jpg, content_type="image/jpeg")

    async def handle_command_http(request: web.Request) -> web.Response:
        is_lb = _is_loopback(request)
        if not _is_allowed_origin(request, cfg.port, is_lb):
            return web.json_response({"ok": False, "error": "forbidden origin"}, status=403)
        if not is_lb and not _is_lan_authenticated(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "invalid json"}, status=400)
        action = str(body.get("action", "")) if isinstance(body, dict) else ""
        if action not in ALLOWED_COMMANDS:
            return web.json_response({"ok": False, "error": "unknown action"}, status=400)
        if not is_lb and action not in LAN_ALLOWED_COMMANDS:
            return web.json_response({"ok": False, "error": "仅限电脑本机执行该校准指令"}, status=403)
        state_machine.handle_command(action)
        await broadcast_pose(force=True)
        return web.json_response({"ok": True, "state": state_machine.state})

    if frame_provider is not None:
        async def tracker_loop(app_ref: web.Application) -> None:
            loop = asyncio.get_running_loop()
            last_big_check = 0.0
            try:
                while True:
                    t0 = time.monotonic()
                    now_ms = int(time.time() * 1000)
                    need_big = state_machine.wants_bigmap_frame(t0 - last_big_check)
                    try:
                        grabbed = await loop.run_in_executor(
                            worker_pool, frame_provider, need_big
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        # A provider exception used to skip the state machine
                        # entirely: an old high-confidence pose could last forever.
                        latest_frame["bgr"] = None
                        await loop.run_in_executor(worker_pool, state_machine.step, None, None, now_ms)
                        await broadcast_pose()
                        print(f"[白银之城导航] 抓屏失败（将重试）: {exc}", file=sys.stderr)
                        await asyncio.sleep(0.15)
                        continue
                    try:
                        loot_bgr: np.ndarray | None = None
                        loot_src_h = 0
                        generation = None
                        if isinstance(grabbed, tuple) and len(grabbed) >= 4:
                            full_bgr, mini_bgr, loot_bgr, loot_src_h = grabbed[0], grabbed[1], grabbed[2], int(grabbed[3])
                            if len(grabbed) >= 5:
                                generation = grabbed[4]
                        else:
                            full_bgr, mini_bgr = grabbed[0], grabbed[1]
                            if full_bgr is not None and full_bgr.size > 0:
                                fh, fw = full_bgr.shape[:2]
                                lr = default_loot_roi(fw, fh)
                                loot_bgr = full_bgr[lr.y : lr.y + lr.height, lr.x : lr.x + lr.width]
                                loot_src_h = fh

                        if need_big:
                            last_big_check = t0
                        if generation is not None and generation != state_machine.capture_generation:
                            latest_frame["bgr"] = None
                            await asyncio.sleep(0.02)
                            continue
                        try:
                            await loop.run_in_executor(
                                worker_pool, state_machine.step, full_bgr, mini_bgr, now_ms, generation
                            )
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            # A decoder/recognizer exception is also an
                            # unavailable pose; never retain high confidence.
                            latest_frame["bgr"] = None
                            await loop.run_in_executor(worker_pool, state_machine.step, None, None, now_ms)
                            await broadcast_pose()
                            raise
                        if generation is not None and generation != state_machine.capture_generation:
                            latest_frame["bgr"] = None
                            await asyncio.sleep(0.02)
                            continue
                        latest_frame["bgr"] = mini_bgr if mini_bgr is not None and mini_bgr.size > 0 else None
                        await broadcast_pose()

                        if auto_marker is not None and progress_store is not None and asset_manager is not None:
                            pose = state_machine.last_pose
                            chests = asset_manager.get_surface_chests()
                            collected_ids = set(progress_store.get_snapshot()["collected"])
                            ev = await loop.run_in_executor(
                                worker_pool,
                                auto_marker.process_tick,
                                t0,
                                pose.state,
                                pose.x,
                                pose.y,
                                pose.confidence,
                                loot_bgr,
                                loot_src_h,
                                chests,
                                collected_ids,
                            )
                            if ev is not None:
                                if ev.mode == "auto":
                                    if not _commit_auto_mark(ev):
                                        continue
                                    await broadcast_progress()
                                await broadcast_auto_mark(ev)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        print(f"[白银之城导航] 抓屏/识别单帧异常（已自动跳过）: {exc}", file=sys.stderr)
                        await asyncio.sleep(0.15)
                        continue

                    elapsed = time.monotonic() - t0
                    effective_hz = getattr(state_machine, "effective_track_hz", lambda hz: hz)(cfg.track_hz)
                    interval = 1.0 / max(1.0, min(15.0, effective_hz))
                    await asyncio.sleep(max(0.02, interval - elapsed))
            except asyncio.CancelledError:
                return

        async def start_bg(app_ref: web.Application) -> None:
            app_ref[TRACKER_TASK_KEY] = asyncio.create_task(tracker_loop(app_ref))

        app.on_startup.append(start_bg)

    async def cleanup_bg_and_pool(app_ref: web.Application) -> None:
        task = app_ref.get(TRACKER_TASK_KEY)
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        for ws in list(ws_clients.keys()):
            try:
                await ws.close()
            except Exception:
                pass
        ws_clients.clear()
        for ws in list(control_clients):
            try:
                await ws.close()
            except Exception:
                pass
        control_clients.clear()
        if control_shutdown_task["task"] is not None:
            control_shutdown_task["task"].cancel()
            control_shutdown_task["task"] = None
        # Shut down worker pool strictly AFTER tracker_loop has cancelled so in-flight grabs finish cleanly.
        worker_pool.shutdown(wait=True)

    app.on_cleanup.append(cleanup_bg_and_pool)

    async def handle_map_webp(request: web.Request) -> web.StreamResponse:
        if not _is_lan_authenticated(request):
            return web.Response(status=401, text="Unauthorized")
        if map_webp_path is None or not map_webp_path.exists():
            return web.Response(status=404, text="map.webp not cached")
        headers = {
            "Content-Type": "image/webp",
            "Cache-Control": "no-cache",
            "Access-Control-Allow-Origin": "https://gucia-library.pages.dev",
        }
        if asset_manager is not None:
            etag = asset_manager.get_etag("map.webp")
            if etag:
                headers["ETag"] = etag
        return web.FileResponse(path=map_webp_path, headers=headers)

    async def _serve_subasset(request: web.Request, kind: str, rel_path: str) -> web.StreamResponse:
        if not _is_lan_authenticated(request):
            return web.Response(status=401, text="Unauthorized")
        if asset_manager is None:
            return web.Response(status=404, text="Asset cache not configured")
        loop = asyncio.get_running_loop()
        fpath = await loop.run_in_executor(None, asset_manager.get_or_fetch_subasset, kind, rel_path)
        if fpath is None or not fpath.exists():
            return web.Response(status=404, text="Not found")
        ext = fpath.suffix.lower()
        ctype = {
            ".svg": "image/svg+xml",
            ".png": "image/png",
            ".webp": "image/webp",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
        }.get(ext, "application/octet-stream")
        return web.FileResponse(
            path=fpath,
            headers={
                "Content-Type": ctype,
                "Cache-Control": "public, max-age=86400",
            },
        )

    async def handle_icon_asset(request: web.Request) -> web.StreamResponse:
        return await _serve_subasset(request, "icons", request.match_info.get("filename", ""))

    async def handle_screenshot_asset(request: web.Request) -> web.StreamResponse:
        return await _serve_subasset(request, "screenshots", request.match_info.get("subpath", ""))

    app.router.add_get("/ws", handle_ws)
    app.router.add_get("/ws/control", handle_ws_control)
    app.router.add_get("/app", handle_app_page)
    app.router.add_get("/static/{filename}", handle_static_ui_asset)
    app.router.add_get("/debug", handle_debug)
    app.router.add_get("/", handle_debug)
    app.router.add_post("/api/ui/lan", handle_ui_lan)
    app.router.add_post("/api/ui/open-map", handle_ui_open_map)
    app.router.add_post("/api/ui/open-debug", handle_ui_open_debug)
    app.router.add_post("/api/ui/open-data-dir", handle_ui_open_data_dir)
    app.router.add_post("/api/ui/select-roi", handle_ui_select_roi)
    app.router.add_post("/api/ui/switch-monitor", handle_ui_switch_monitor)
    app.router.add_post("/api/ui/auto-mark", handle_ui_auto_mark)
    app.router.add_post("/api/ui/language", handle_ui_language)
    app.router.add_post("/api/ui/performance", handle_ui_performance)
    app.router.add_post("/api/auto-mark/undo", handle_auto_mark_undo)
    app.router.add_post("/api/auto-mark/confirm", handle_auto_mark_confirm)
    app.router.add_post("/api/auto-mark/dismiss", handle_auto_mark_dismiss)
    app.router.add_get("/map", handle_map_redirect)
    app.router.add_get("/mobile", handle_map_redirect)
    app.router.add_get("/gucia", handle_map_redirect)
    app.router.add_get("/gucia/", handle_gucia_index)
    app.router.add_get("/gucia/{subpath:.+}", handle_gucia_file)
    app.router.add_get("/sp-nav/{filename}", handle_sp_nav_asset)
    app.router.add_get("/qr", handle_qr_page)
    app.router.add_get("/mobile/manifest.webmanifest", handle_manifest)
    app.router.add_get("/mobile/icon-192.png", handle_mobile_icon)
    app.router.add_get("/mobile/vendor/{filename}", handle_vendor_asset)
    app.router.add_post("/api/pair", handle_pair)
    app.router.add_post("/api/logout", handle_logout)
    app.router.add_post("/api/lan/rotate", handle_lan_rotate)
    app.router.add_post("/api/assets/refresh", handle_assets_refresh)
    app.router.add_get("/api/meta", handle_meta)
    app.router.add_get("/api/progress", handle_progress_get)
    app.router.add_get("/api/progress/export", handle_progress_export)
    app.router.add_post("/api/progress", handle_progress_post)
    app.router.add_get("/api/state", handle_state)
    app.router.add_get("/api/frame.jpg", handle_frame)
    app.router.add_get("/assets/map.webp", handle_map_webp)
    app.router.add_get("/assets/icons/{filename}", handle_icon_asset)
    app.router.add_get("/assets/screenshots/{subpath:.+}", handle_screenshot_asset)
    app.router.add_post("/api/command", handle_command_http)
    return app


class ReplayProvider:
    """Feeds deterministic screenshots for end-to-end verification without a live game."""

    def __init__(self, bigmap_path: Path, gameplay_path: Path, bigmap_frames: int = 2) -> None:
        self._big = cv2.imread(str(bigmap_path))
        self._game = cv2.imread(str(gameplay_path))
        if self._big is None or self._game is None:
            raise FileNotFoundError("Replay fixture images could not be loaded")
        h, w = self._game.shape[:2]
        roi = default_minimap_roi(w, h)
        self._mini = self._game[roi.y : roi.y + roi.height, roi.x : roi.x + roi.width].copy()
        self._remaining_big = bigmap_frames

    def __call__(self, need_big: bool) -> tuple[np.ndarray | None, np.ndarray]:
        if self._remaining_big > 0:
            self._remaining_big -= 1
            return (self._big, self._mini)
        return (self._game if need_big else None, self._mini)


class NavEngineService:
    """Unified background service powering the native desktop app with hot LAN toggle & asset sync."""

    def __init__(
        self,
        config_path: Path = Path("config.json"),
        data_dir: Path = Path("data"),
        replay_bigmap: Path | None = None,
        replay_gameplay: Path | None = None,
        auto_exit_on_control_close: bool = False,
    ) -> None:
        self.config_path = Path(config_path)
        self.data_dir = Path(data_dir)
        self._replay_bigmap = replay_bigmap
        self._replay_gameplay = replay_gameplay
        self._auto_exit_on_control_close = auto_exit_on_control_close

        self.cfg: AppConfig = load_config(self.config_path)
        token = ensure_lan_token(self.cfg, self.config_path)
        self.auth = LanAuthManager(token)
        self.progress_store = ProgressStore(self.data_dir / "progress.json")
        self.asset_manager = MobileAssetManager(self.data_dir)
        self.auto_marker = AutoChestMarker(enabled=self.cfg.auto_mark_chests)

        self._cap_lock = threading.Lock()
        self._monitor_switch_lock = threading.Lock()
        self._cfg_lock = threading.Lock()
        self._lan_lock = threading.Lock()
        self._capturer: ScreenCapturer | None = None
        self._roi: RoiRect | None = None
        self._big_matcher: BigMapMatcher | None = None
        self._mini_tracker: MinimapTracker | None = None
        self._sm: NavStateMachine | None = None

        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._runner: web.AppRunner | None = None
        self._app: web.Application | None = None
        self._loopback_site: web.TCPSite | None = None
        self._lan_site: web.TCPSite | None = None
        self._lan_ip: str | None = None
        self._ready = threading.Event()
        self._closing = threading.Event()
        self._stopped = threading.Event()
        self._last_sync_status: str = "准备中..."
        self._init_error: str | None = None

    @property
    def is_ready(self) -> bool:
        return self._ready.is_set()

    @property
    def init_error(self) -> str | None:
        return self._init_error

    @property
    def last_sync_status(self) -> str:
        return self._last_sync_status

    @property
    def port(self) -> int:
        return self.cfg.port

    @property
    def local_map_url(self) -> str:
        return f"http://127.0.0.1:{self.cfg.port}/gucia/"

    @property
    def debug_url(self) -> str:
        return f"http://127.0.0.1:{self.cfg.port}/debug"

    def get_lan_status(self) -> dict[str, Any]:
        with self._lan_lock:
            lan_site = self._lan_site
            lan_ip = self._lan_ip
        enabled = lan_site is not None and lan_ip is not None
        url = (
            f"http://{lan_ip}:{self.cfg.port}/gucia/?token={quote(self.auth.lan_token)}"
            if enabled and lan_ip
            else ""
        )
        return {
            "enabled": enabled,
            "lan_ip": lan_ip,
            "pair_code": self.auth.pair_code,
            "lan_token": self.auth.lan_token,
            "pair_url": url,
        }

    def start_background(
        self,
        on_status: Callable[[str], None] | None = None,
        on_ready: Callable[[bool, str | None], None] | None = None,
    ) -> None:
        """Start CV engine and loopback HTTP/WS server on a daemon thread."""
        cv2.setNumThreads(2)

        def _notify(msg: str) -> None:
            self._last_sync_status = msg
            if on_status is not None:
                try:
                    on_status(msg)
                except Exception:
                    pass

        def _worker() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop
            try:
                _notify("正在加载 6144×4096 底图与特征索引...")
                assets = load_map_assets(self.data_dir)
                self._big_matcher = BigMapMatcher(assets)
                self._mini_tracker = MinimapTracker(assets, confidence_threshold=self.cfg.confidence_threshold)

                _notify("正在准备 Gucia 标点与地图组件缓存...")
                init_sync = self.asset_manager.ensure_local_cache(include_map_webp=False)
                surf_n = len(init_sync.surface_marker_ids)
                if init_sync.offline:
                    self._last_sync_status = f"离线模式（本地标点 {surf_n} 个）"
                else:
                    self._last_sync_status = f"已就绪（地表标点 {surf_n} 个）"

                is_replay = bool(self._replay_bigmap and self._replay_gameplay)

                def persist_scale(scale: float, mode: str) -> None:
                    if is_replay:
                        return
                    with self._cfg_lock:
                        self.cfg.minimap_scale = round(scale, 4)
                        self.cfg.minimap_mode = mode
                        save_config(self.cfg, self.config_path)

                self._sm = NavStateMachine(
                    self.cfg,
                    self._big_matcher,
                    self._mini_tracker,
                    on_scale_calibrated=persist_scale,
                )

                if is_replay:
                    assert self._replay_bigmap and self._replay_gameplay
                    provider: Any = ReplayProvider(self._replay_bigmap, self._replay_gameplay)
                else:
                    self._capturer = ScreenCapturer(monitor_index=self.cfg.monitor_index)
                    mon_w, mon_h = self._capturer.monitor_size()
                    if self._capturer.monitor_index != self.cfg.monitor_index:
                        # Fresh setup (0) or missing monitor: accurately record
                        # selected screen and don't reuse geometry from another.
                        with self._cfg_lock:
                            self.cfg.monitor_index = self._capturer.monitor_index
                            self.cfg.minimap_roi = None
                            self.cfg.minimap_scale = None
                            save_config(self.cfg, self.config_path)
                        self._sm.handle_command("recalibrate_scale")
                    self._roi = self.cfg.minimap_roi or default_minimap_roi(mon_w, mon_h)

                    def live_provider(need_big: bool) -> tuple[np.ndarray | None, np.ndarray | None, np.ndarray | None, int, int]:
                        with self._cap_lock:
                            cap = self._capturer
                            roi = self._roi
                            generation = self._sm.capture_generation
                            if cap is None or roi is None:
                                return (None, None, None, 0, generation)
                            mon_w, mon_h = cap.monitor_size()
                            want_loot = (
                                self.auto_marker.enabled
                                and self.auto_marker.detector_ready
                                and self._sm is not None
                                and (
                                    self._sm.state == "tracking"
                                    or (self._sm.state == "lost" and self.auto_marker.has_recent_pose(time.monotonic()))
                                )
                            )
                            if need_big:
                                full_img, mini_img = cap.grab_full_and_roi(roi)
                                loot_img = None
                                if want_loot and full_img is not None and full_img.size > 0:
                                    fh, fw = full_img.shape[:2]
                                    lr = default_loot_roi(fw, fh)
                                    loot_img = full_img[lr.y : lr.y + lr.height, lr.x : lr.x + lr.width].copy()
                                    return (full_img, mini_img, loot_img, fh, generation)
                                return (full_img, mini_img, None, 0, generation)
                            if want_loot:
                                lr = default_loot_roi(mon_w, mon_h)
                                mini_img, loot_img, fh = cap.grab_mini_and_loot(roi, lr)
                                return (None, mini_img, loot_img, fh, generation)
                            return (None, cap.grab_roi(roi), None, 0, generation)

                    provider = live_provider

                self._app = create_app(
                    self._sm,
                    config=self.cfg,
                    frame_provider=provider,
                    map_webp_path=self.data_dir / "map.webp",
                    progress_store=self.progress_store,
                    asset_manager=self.asset_manager,
                    auth_manager=self.auth,
                    on_refresh_assets=self.refresh_assets_sync,
                    on_rotate_lan=self._rotate_credentials_and_save,
                    lan_status_getter=self.get_lan_status,
                    control_state_getter=self._get_control_state_for_web,
                    on_toggle_lan=self._toggle_lan_from_ui,
                    on_switch_monitor=self.switch_monitor,
                    on_select_roi=self.launch_roi_selector_async,
                    on_open_data_dir=self.open_data_dir,
                    on_control_clients_empty=(self.request_stop_async if self._auto_exit_on_control_close else None),
                    auto_marker=self.auto_marker,
                    on_toggle_auto_mark=self._toggle_auto_mark_from_ui,
                    on_set_language=self._set_language_from_ui,
                    on_set_performance=self._set_performance_from_ui,
                )

                async def _boot() -> None:
                    assert self._app is not None
                    self._runner = web.AppRunner(self._app)
                    await self._runner.setup()
                    self._loopback_site = web.TCPSite(self._runner, "127.0.0.1", self.cfg.port)
                    await self._loopback_site.start()

                if self._closing.is_set():
                    return

                loop.run_until_complete(_boot())
                if self._closing.is_set():
                    return
                self._ready.set()
                if on_ready is not None:
                    on_ready(True, None)

                # Kick off a silent background ETag check against upstream Gucia Library.
                threading.Thread(
                    target=self._silent_startup_sync,
                    args=(on_status,),
                    daemon=True,
                    name="sp-nav-etag-sync",
                ).start()

                if not self._closing.is_set():
                    loop.run_forever()
            except Exception as exc:
                if not self._closing.is_set():
                    self._init_error = str(exc)
                    self._last_sync_status = f"启动失败：{exc}"
                    if on_ready is not None:
                        on_ready(False, str(exc))
            finally:
                try:
                    loop.run_until_complete(self._async_shutdown())
                except Exception:
                    pass
                with self._cap_lock:
                    if self._capturer is not None:
                        self._capturer.close()
                        self._capturer = None
                loop.close()
                self._stopped.set()

        self._thread = threading.Thread(target=_worker, daemon=True, name="sp-nav-engine")
        self._thread.start()

    def _silent_startup_sync(self, on_status: Callable[[str], None] | None) -> None:
        try:
            res = self.refresh_assets_sync()
            surf_n = len(res.surface_marker_ids)
            if res.warning:
                msg = f"同步提醒：{res.warning}"
            elif res.offline:
                msg = f"离线使用本地缓存（地表标点 {surf_n} 个）"
            elif res.updated_files:
                msg = f"已自动同步网站更新（{', '.join(res.updated_files)}，标点 {surf_n} 个）"
            else:
                msg = f"地图与标点已是最新（地表 {surf_n} 个）"
            self._last_sync_status = msg
            if on_status is not None:
                on_status(msg)
        except Exception:
            pass

    def _rotate_credentials_and_save(self) -> tuple[str, str]:
        with self._cfg_lock:
            new_tok, new_code = self.auth.rotate()
            self.cfg.lan_token = new_tok
            save_config(self.cfg, self.config_path)
            return (new_tok, new_code)

    def _run_coro(self, coro: Any, timeout: float = 10.0) -> Any:
        if self._loop is None or self._loop.is_closed():
            raise RuntimeError("服务尚未启动")
        fut: Future[Any] = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return fut.result(timeout=timeout)

    def refresh_assets_sync(self) -> AssetSyncResult:
        """Check upstream ETags, hot-swap map.webp CV assets if updated, and notify web clients."""
        res = self.asset_manager.refresh_site_bundle(include_map_webp=True)
        if "map.webp" in res.updated_files and self._big_matcher and self._mini_tracker:
            new_assets = load_map_assets(self.data_dir)
            self._big_matcher.update_assets(new_assets)
            self._mini_tracker.update_assets(new_assets)
        if res.updated_files and self._app is not None and self._loop is not None and not self._loop.is_closed():
            ver = res.etags.get("data.js") or res.etags.get("map.webp") or str(int(res.checked_at))
            try:
                self._run_coro(self._app[BROADCAST_ASSETS_KEY](res.updated_files, ver), timeout=3.0)
            except Exception:
                pass
        return res

    def enable_lan(self, ip: str) -> dict[str, Any]:
        """Hot-bind a LAN TCPSite on the selected private IPv4 without restarting loopback."""
        if not ip:
            raise ValueError("未检测到可用局域网 IP")
        if not self._ready.is_set() or self._runner is None:
            raise RuntimeError("导航引擎仍在初始化中，请稍候再试")

        async def _do() -> None:
            assert self._runner is not None
            with self._lan_lock:
                old_site = self._lan_site
                old_ip = self._lan_ip
            if old_site is not None and old_ip == ip:
                return
            if old_site is None:
                self.auth.regenerate_pair_code()
            new_site = web.TCPSite(self._runner, ip, self.cfg.port)
            await new_site.start()
            with self._lan_lock:
                self._lan_site = new_site
                self._lan_ip = ip
            if old_site is not None:
                if self._app is not None:
                    await self._app[DISCONNECT_LAN_KEY]()
                await old_site.stop()

        self._run_coro(_do())
        return self.get_lan_status()

    def disable_lan(self) -> dict[str, Any]:
        """Immediately kick all LAN WebSockets and stop the LAN TCPSite (loopback untouched)."""
        async def _do() -> None:
            if self._app is not None:
                await self._app[DISCONNECT_LAN_KEY]()
            with self._lan_lock:
                old_site = self._lan_site
                self._lan_site = None
                self._lan_ip = None
            if old_site is not None:
                await old_site.stop()

        self._run_coro(_do())
        return self.get_lan_status()

    def rotate_lan(self) -> dict[str, Any]:
        """Rotate lan_token + pair_code, persist config, and immediately kick active LAN WS."""
        self._rotate_credentials_and_save()
        if self._app is not None and self._loop is not None and not self._loop.is_closed():
            self._run_coro(self._app[DISCONNECT_LAN_KEY]())
        return self.get_lan_status()

    def notify_progress_changed(self) -> None:
        if self._app is not None and self._loop is not None and not self._loop.is_closed():
            try:
                self._run_coro(self._app[BROADCAST_PROGRESS_KEY](), timeout=3.0)
            except Exception:
                pass

    def send_command(self, action: str) -> None:
        if self._sm is None or action not in ALLOWED_COMMANDS:
            return
        self._sm.handle_command(action)

    def update_roi(self, roi: RoiRect) -> None:
        with self._cap_lock:
            # Invalidate frames already captured from the old rectangle before
            # saving new calibration settings and allowing another grab.
            if self._sm is not None:
                self._sm.handle_command("recalibrate_scale")
            with self._cfg_lock:
                previous = (self.cfg.minimap_roi, self.cfg.minimap_scale)
                self.cfg.minimap_roi = roi
                self.cfg.minimap_scale = None
                try:
                    save_config(self.cfg, self.config_path)
                except Exception:
                    self.cfg.minimap_roi, self.cfg.minimap_scale = previous
                    raise
            self._roi = roi

    def switch_monitor(self, monitor_index: int) -> None:
        with self._monitor_switch_lock:
            self._switch_monitor_locked(monitor_index)

    def _switch_monitor_locked(self, monitor_index: int) -> None:
        target_idx = int(monitor_index)
        target = next((m for m in list_monitors() if m["index"] == target_idx), None)
        if target is None:
            raise ValueError("所选显示器不存在，请刷新显示器列表")
        with self._cap_lock:
            current = self._capturer
            if current is not None and current.monitor_index == target_idx:
                rect = current.monitor_rect
                if all(rect[k] == target[k] for k in ("left", "top", "width", "height")):
                    # DXCAM camera instances are shared for an output; recreating
                    # the same selection can release the camera still in use.
                    return
        # Create and verify new capturer FIRST so failure never kills active capture.
        new_cap = ScreenCapturer(monitor_index=target_idx)
        mon_w, mon_h = new_cap.monitor_size()
        new_roi = default_minimap_roi(mon_w, mon_h)
        old_cap: ScreenCapturer | None = None
        try:
            with self._cap_lock:
                if self._sm is not None:
                    self._sm.handle_command("recalibrate_scale")
                with self._cfg_lock:
                    previous = (self.cfg.monitor_index, self.cfg.minimap_roi, self.cfg.minimap_scale)
                    self.cfg.monitor_index = target_idx
                    self.cfg.minimap_roi = new_roi
                    self.cfg.minimap_scale = None
                    try:
                        save_config(self.cfg, self.config_path)
                    except Exception:
                        self.cfg.monitor_index, self.cfg.minimap_roi, self.cfg.minimap_scale = previous
                        raise
                old_cap = self._capturer
                self._capturer = new_cap
                self._roi = new_roi
        except Exception:
            new_cap.close()
            raise
        if old_cap is not None:
            try:
                old_cap.close()
            except Exception:
                pass

    def get_ui_snapshot(self) -> dict[str, Any]:
        pose = self._sm.last_pose.to_dict() if self._sm is not None else {
            "state": "loading",
            "x": 0.0,
            "y": 0.0,
            "heading": 0.0,
            "confidence": 0.0,
        }
        lb_n, lan_n = self._app[CLIENT_COUNTS_KEY]() if self._app is not None else (0, 0)
        _, surf_ids = self.asset_manager.get_marker_sets()
        prog = self.progress_store.get_snapshot(surface_ids=surf_ids if surf_ids else None)
        mini_bgr = self._app[LATEST_FRAME_KEY]["bgr"] if self._app is not None else None
        with self._cap_lock:
            backend = self._capturer.backend_name if self._capturer is not None else "replay"
        return {
            "ready": self.is_ready,
            "pose": pose,
            "scale": round(self._sm.scale, 3) if (self._sm and self._sm.scale) else None,
            "backend": backend,
            "clients_loopback": lb_n,
            "clients_lan": lan_n,
            "surface_collected_count": prog["surface_collected_count"] if surf_ids else 0,
            "surface_total": len(surf_ids),
            "total_collected": prog["total_collected"],
            "sync_status": self._last_sync_status,
            "lan": self.get_lan_status(),
            "auto_mark": self.auto_marker.get_status(),
            "language": self.cfg.language,
            "mini_bgr": mini_bgr,
        }

    async def _async_shutdown(self) -> None:
        with self._lan_lock:
            lan_site = self._lan_site
            self._lan_site = None
            self._lan_ip = None
        if lan_site is not None:
            try:
                await lan_site.stop()
            except Exception:
                pass
        if self._loopback_site is not None:
            try:
                await self._loopback_site.stop()
            except Exception:
                pass
            self._loopback_site = None
        if self._runner is not None:
            try:
                await self._runner.cleanup()
            except Exception:
                pass
            self._runner = None

    def _toggle_auto_mark_from_ui(self, enabled: bool) -> dict[str, Any]:
        val = self.auto_marker.set_enabled(enabled)
        with self._cfg_lock:
            self.cfg.auto_mark_chests = val
            save_config(self.cfg, self.config_path)
        return self.auto_marker.get_status()

    def _set_language_from_ui(self, language: str) -> str:
        allowed = {"auto", "zh-CN", "zh-TW", "en", "ja", "ko"}
        lang = language if language in allowed else "auto"
        with self._cfg_lock:
            self.cfg.language = lang
            save_config(self.cfg, self.config_path)
        return lang

    def _set_performance_from_ui(self, mode: str) -> float:
        with self._cfg_lock:
            rate = self.cfg.set_performance_mode(mode)
            save_config(self.cfg, self.config_path)
        return rate

    def _get_control_state_for_web(self) -> dict[str, Any]:
        from tracker.capture import list_monitors

        snap = self.get_ui_snapshot()
        now = time.monotonic()
        cached = getattr(self, "_ui_hardware_cache", None)
        if cached is None or now - cached[0] > 4.0:
            try:
                monitors = list_monitors()
            except Exception:
                monitors = [{"index": 1, "width": 1920, "height": 1080}]
            ips = detect_lan_ipv4_candidates() or ["127.0.0.1"]
            self._ui_hardware_cache = (now, monitors, ips)
        _, snap["monitors"], snap["lan_ips"] = self._ui_hardware_cache
        snap["monitor_index"] = self.cfg.monitor_index
        return snap

    async def _toggle_lan_from_ui(self, enabled: bool, ip: str) -> dict[str, Any]:
        if enabled:
            if not ip:
                cands = detect_lan_ipv4_candidates()
                ip = cands[0] if cands else "127.0.0.1"
            if not self._ready.is_set() or self._runner is None:
                raise RuntimeError("导航引擎仍在初始化中，请稍候再试")
            with self._lan_lock:
                old_site = self._lan_site
                old_ip = self._lan_ip
            if old_site is not None and old_ip == ip:
                return self.get_lan_status()
            if old_site is None:
                self.auth.regenerate_pair_code()
            new_site = web.TCPSite(self._runner, ip, self.cfg.port)
            await new_site.start()
            with self._lan_lock:
                self._lan_site = new_site
                self._lan_ip = ip
            if old_site is not None:
                if self._app is not None:
                    await self._app[DISCONNECT_LAN_KEY]()
                await old_site.stop()
            return self.get_lan_status()

        if self._app is not None:
            await self._app[DISCONNECT_LAN_KEY]()
        with self._lan_lock:
            old_site = self._lan_site
            self._lan_site = None
            self._lan_ip = None
        if old_site is not None:
            await old_site.stop()
        return self.get_lan_status()

    def open_data_dir(self) -> None:
        d = self.data_dir.resolve()
        d.mkdir(parents=True, exist_ok=True)
        try:
            os.startfile(str(d))
        except Exception:
            pass

    def launch_roi_selector_async(self) -> None:
        def _run() -> None:
            try:
                before = self.config_path.stat().st_mtime if self.config_path.exists() else 0.0
                subprocess.run(
                    [sys.executable, "-m", "tracker.roi_selector", "--config", str(self.config_path)],
                    check=False,
                )
                after = self.config_path.stat().st_mtime if self.config_path.exists() else 0.0
                if after != before and self.config_path.exists():
                    reloaded = load_config(self.config_path)
                    if reloaded.minimap_roi is not None:
                        self.update_roi(reloaded.minimap_roi)
            except Exception:
                pass

        threading.Thread(target=_run, daemon=True, name="sp-nav-roi-sub").start()

    def request_stop_async(self) -> None:
        self._closing.set()
        if self._loop is not None and not self._loop.is_closed():
            try:
                self._loop.call_soon_threadsafe(self._loop.stop)
            except RuntimeError:
                pass

    def wait_until_stopped(self) -> None:
        if self._thread is not None:
            while self._thread.is_alive():
                self._thread.join(timeout=0.5)

    def stop(self) -> None:
        self._closing.set()
        loop = self._loop
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(loop.stop)
            except RuntimeError:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=4.0)


def main() -> None:
    # Cap OpenCV thread pool to 2 threads so it never contends with Unreal Engine 5.
    cv2.setNumThreads(2)
    parser = argparse.ArgumentParser(description="Silver Palace secondary-monitor CV navigator")
    parser.add_argument("--config", type=Path, default=Path("config.json"))
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--host", type=str, default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--lan", action="store_true", help="Enable LAN wireless phone secondary monitor")
    parser.add_argument("--replay-bigmap", type=Path, default=None)
    parser.add_argument("--replay-gameplay", type=Path, default=None)
    args = parser.parse_args()

    cfg = load_config(args.config)
    port = args.port or cfg.port
    cfg.port = port
    host = args.host or ("0.0.0.0" if args.lan else cfg.host)
    is_replay = bool(args.replay_bigmap and args.replay_gameplay)

    print("[白银之城导航] 正在加载 6144x4096 底图与特征索引（首次运行将自动下载 map.webp）...")
    assets = load_map_assets(args.data_dir)
    big_matcher = BigMapMatcher(assets)
    mini_tracker = MinimapTracker(assets, confidence_threshold=cfg.confidence_threshold)

    asset_mgr = MobileAssetManager(args.data_dir)
    sync_res = asset_mgr.ensure_local_cache(include_map_webp=False)
    print(f"[白银之城导航] 本地标点缓存已就绪（地表 {len(sync_res.surface_marker_ids)} 个）")

    progress_store = ProgressStore(args.data_dir / "progress.json")
    token = ensure_lan_token(cfg, args.config)
    auth_mgr = LanAuthManager(token)

    def persist_scale(scale: float, mode: str) -> None:
        if is_replay:
            return
        cfg.minimap_scale = round(scale, 4)
        cfg.minimap_mode = mode
        save_config(cfg, args.config)
        print(f"[白银之城导航] 已自动标定小地图比例 scale={cfg.minimap_scale} ({mode}) 并写入 {args.config}")

    sm = NavStateMachine(cfg, big_matcher, mini_tracker, on_scale_calibrated=persist_scale)
    auto_marker = AutoChestMarker(enabled=cfg.auto_mark_chests)

    capturer: ScreenCapturer | None = None
    if is_replay:
        assert args.replay_bigmap is not None and args.replay_gameplay is not None
        provider: Any = ReplayProvider(args.replay_bigmap, args.replay_gameplay)
        print("[白银之城导航] 已进入实机截图回放模式")
    else:
        capturer = ScreenCapturer(monitor_index=cfg.monitor_index)
        mon_w, mon_h = capturer.monitor_size()
        if capturer.monitor_index != cfg.monitor_index:
            cfg.monitor_index = capturer.monitor_index
            cfg.minimap_roi = None
            cfg.minimap_scale = None
            save_config(cfg, args.config)
            sm.handle_command("recalibrate_scale")
        roi: RoiRect = cfg.minimap_roi or default_minimap_roi(mon_w, mon_h)
        print(
            f"[白银之城导航] 抓屏显示器 #{cfg.monitor_index} ({mon_w}x{mon_h})，"
            f"后端={capturer.backend_name}，小地图框={roi}"
        )

        def live_provider(need_big: bool) -> tuple[np.ndarray | None, np.ndarray, np.ndarray | None, int, int]:
            assert capturer is not None
            generation = sm.capture_generation
            cw, ch = capturer.monitor_size()
            want_loot = (
                auto_marker.enabled
                and auto_marker.detector_ready
                and (
                    sm.state == "tracking"
                    or (sm.state == "lost" and auto_marker.has_recent_pose(time.monotonic()))
                )
            )
            if need_big:
                full_img, mini_img = capturer.grab_full_and_roi(roi)
                if want_loot and full_img is not None and full_img.size > 0:
                    fh, fw = full_img.shape[:2]
                    lr = default_loot_roi(fw, fh)
                    loot_img = full_img[lr.y : lr.y + lr.height, lr.x : lr.x + lr.width].copy()
                    return (full_img, mini_img, loot_img, fh, generation)
                return (full_img, mini_img, None, 0, generation)
            if want_loot:
                lr = default_loot_roi(cw, ch)
                mini_img, loot_img, fh = capturer.grab_mini_and_loot(roi, lr)
                return (None, mini_img, loot_img, fh, generation)
            return (None, capturer.grab_roi(roi), None, 0, generation)

        provider = live_provider

    lan_ips = detect_lan_ipv4_candidates()
    primary_ip = lan_ips[0] if lan_ips else "127.0.0.1"

    def rotate_cli() -> tuple[str, str]:
        nt, nc = auth_mgr.rotate()
        cfg.lan_token = nt
        save_config(cfg, args.config)
        return (nt, nc)

    def toggle_auto_mark_cli(enabled: bool) -> dict[str, Any]:
        val = auto_marker.set_enabled(enabled)
        cfg.auto_mark_chests = val
        save_config(cfg, args.config)
        return auto_marker.get_status()

    app = create_app(
        sm,
        config=cfg,
        frame_provider=provider,
        map_webp_path=args.data_dir / "map.webp",
        progress_store=progress_store,
        asset_manager=asset_mgr,
        auth_manager=auth_mgr,
        on_rotate_lan=rotate_cli,
        lan_status_getter=lambda: {"enabled": bool(args.lan), "lan_ip": primary_ip if args.lan else None},
        auto_marker=auto_marker,
        on_toggle_auto_mark=toggle_auto_mark_cli,
    )
    print(f"[白银之城导航] 电脑副屏地图（100%原版Gucia）：http://127.0.0.1:{port}/gucia/")
    print(f"[白银之城导航] 调试面板：http://127.0.0.1:{port}/debug")
    if args.lan:
        pair_url = f"http://{primary_ip}:{port}/gucia/?token={quote(auth_mgr.lan_token)}"
        print(f"[白银之城导航] 手机无线副屏已开启：{pair_url}")
        print(f"[白银之城导航] 6 位启动配对码：{auth_mgr.pair_code}")
        print(f"[白银之城导航] 高清扫码页（本机打开）：http://127.0.0.1:{port}/qr")
        print(render_qr_terminal(pair_url))
    try:
        web.run_app(app, host=host, port=port, print=None)
    finally:
        if capturer is not None:
            capturer.close()


if __name__ == "__main__":
    main()
