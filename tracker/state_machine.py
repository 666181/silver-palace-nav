from __future__ import annotations

import math
import threading
from dataclasses import dataclass
from typing import Any, Callable

import cv2
import numpy as np

from tracker.config import AppConfig, normalize_minimap_mode, px_to_leaflet
from tracker.minimap_tracker import extract_center_heading


@dataclass(frozen=True)
class PoseMessage:
    state: str
    x: float
    y: float
    lat: float
    lng: float
    heading: float
    confidence: float
    mode: str
    timestamp: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": "pose",
            "state": self.state,
            "x": round(self.x, 2),
            "y": round(self.y, 2),
            "lat": round(self.lat, 2),
            "lng": round(self.lng, 2),
            "heading": round(self.heading, 1),
            "confidence": round(self.confidence, 3),
            "mode": self.mode,
            "timestamp": self.timestamp,
        }


def _smooth_angle_deg(prev_deg: float, new_deg: float, alpha: float) -> float:
    """按最短圆弧对罗盘角度做平滑插值，避免 180° 掉头时向量抵消回退到 0°。"""
    delta = (new_deg - prev_deg + 180.0) % 360.0 - 180.0
    return float((prev_deg + alpha * delta) % 360.0)


def _gray_thumb(bgr: np.ndarray, size: tuple[int, int]) -> np.ndarray | None:
    if bgr is None or bgr.size == 0 or bgr.shape[0] < 4 or bgr.shape[1] < 4:
        return None
    small = cv2.resize(bgr, size, interpolation=cv2.INTER_AREA)
    return cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)


class NavStateMachine:
    """Thread-safe two-stage localization state machine: Big-Map Lock -> Calibrate -> Local Track."""

    def __init__(
        self,
        config: AppConfig,
        bigmap_matcher: Any,
        minimap_tracker: Any,
        on_scale_calibrated: Callable[[float, str], None] | None = None,
    ) -> None:
        self._cfg = config
        self._big = bigmap_matcher
        self._mini = minimap_tracker
        self._on_scale_calibrated = on_scale_calibrated
        self._lock = threading.RLock()

        self._state: str = "idle"
        self._state_before_pause: str = "idle"
        self._pre_lock_state: str = "idle"
        self._pre_lock_xy: tuple[float, float] = (3072.0, 2048.0)

        self._x: float = 3072.0
        self._y: float = 2048.0
        self._heading: float = 0.0
        self._has_heading: bool = False
        self._confidence: float = 0.0
        self._configured_mode: str = normalize_minimap_mode(config.minimap_mode)
        self._mode: str = "rotating" if self._configured_mode == "rotating" else "north_up"
        self._map_rot_deg: float = 0.0
        self._zero_rot_streak: int = 0
        self._scale: float | None = config.minimap_scale

        # Big-map lock confirmation buffer
        self._candidate_xy: tuple[float, float] | None = None
        self._lock_confirmed: bool = False
        self._manual_bigmap_requested: bool = False
        self._bigmap_holding: bool = False

        # CPU-saving frame-change thumbnails
        self._last_mini_thumb: np.ndarray | None = None
        self._last_failed_big_thumb: np.ndarray | None = None

        # 免按 M 键全局小地图直接锁点状态（冷却、失败去重与中等置信度 2 帧确认）
        self._last_global_mini_ms: int = -10_000
        self._last_failed_global_thumb: np.ndarray | None = None
        self._global_candidate_xy: tuple[float, float] | None = None

        # Consecutive miss counters
        self._miss_count: int = 0
        self._calibrate_misses: int = 0
        self._last_pose: PoseMessage = self._make_pose(0)

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    @property
    def last_pose(self) -> PoseMessage:
        with self._lock:
            return self._last_pose

    @property
    def scale(self) -> float | None:
        with self._lock:
            return self._scale

    @property
    def configured_mode(self) -> str:
        """返回用户配置的小地图视角模式偏好（auto / north_up / rotating）。"""
        with self._lock:
            return self._configured_mode

    @property
    def map_rot_deg(self) -> float:
        """返回旋转小地图当前的画面旋转角（0=正北朝上，90=正东朝上）。"""
        with self._lock:
            return self._map_rot_deg

    def set_minimap_mode(self, mode: str) -> str:
        """运行时切换小地图视角模式（auto / north_up / rotating），立即生效无需重启。"""
        with self._lock:
            norm = normalize_minimap_mode(mode)
            self._configured_mode = norm
            if norm == "north_up":
                self._mode = "north_up"
                self._map_rot_deg = 0.0
            elif norm == "rotating":
                self._mode = "rotating"
            self._zero_rot_streak = 0
            self._last_mini_thumb = None
            self._make_pose(self._last_pose.timestamp)
            return norm

    @property
    def lock_confirmed(self) -> bool:
        """Whether two consecutive big-map frames agreed on the player position."""
        with self._lock:
            return bool(self._lock_confirmed)

    def wants_bigmap_frame(self, elapsed_since_last_big: float) -> bool:
        """Decide whether a full-screen big-map grab is needed now (avoids SIFT during healthy tracking)."""
        with self._lock:
            if self._state == "paused":
                return False
            if self._manual_bigmap_requested:
                return elapsed_since_last_big >= 0.35
            if self._state == "locking":
                return elapsed_since_last_big >= 0.45
            if self._state == "tracking":
                # Zero full-screen grabs while minimap tracks cleanly; check immediately once minimap drops.
                if self._bigmap_holding:
                    return elapsed_since_last_big >= 0.65
                if self._miss_count >= 1:
                    return elapsed_since_last_big >= 0.35
                return False
            # idle / lost / calibrating: calm 1.2s polling
            return elapsed_since_last_big >= 1.20

    def force_locked_for_test(self, x: float, y: float, heading: float = 0.0) -> None:
        """Helper for deterministic state-machine tests starting in TRACKING."""
        with self._lock:
            self._state = "tracking"
            self._x = float(x)
            self._y = float(y)
            self._heading = float(heading)
            self._has_heading = True
            self._confidence = 0.9
            self._miss_count = 0
            self._bigmap_holding = False
            self._last_mini_thumb = None
            self._last_pose = self._make_pose(0)

    def _update_heading(self, new_deg: float, *, is_move_fallback: bool = False) -> None:
        """按转向幅度自适应平滑玩家朝向：微抖稳态收敛，大角度转向快速跟手。"""
        norm_deg = float(new_deg % 360.0)
        if not self._has_heading:
            self._heading = norm_deg
            self._has_heading = True
            return
        abs_delta = abs((norm_deg - self._heading + 180.0) % 360.0 - 180.0)
        if is_move_fallback:
            alpha = 0.40
        elif abs_delta < 6.0:
            alpha = 0.35
        elif abs_delta < 25.0:
            alpha = 0.55
        else:
            alpha = 0.72
        self._heading = _smooth_angle_deg(self._heading, norm_deg, alpha=alpha)

    def _make_pose(self, now_ms: int) -> PoseMessage:
        lat, lng = px_to_leaflet(self._x, self._y)
        pose = PoseMessage(
            state=self._state,
            x=self._x,
            y=self._y,
            lat=lat,
            lng=lng,
            heading=self._heading,
            confidence=self._confidence,
            mode=self._mode,
            timestamp=now_ms,
        )
        self._last_pose = pose
        return pose

    def handle_command(self, action: str) -> None:
        with self._lock:
            if action == "toggle_pause":
                if self._state == "paused":
                    self._state = self._state_before_pause
                    self._miss_count = 0
                    self._last_mini_thumb = None
                else:
                    self._state_before_pause = self._state
                    self._state = "paused"
                self._make_pose(self._last_pose.timestamp)
            elif action == "lock_bigmap":
                self._manual_bigmap_requested = True
                self._candidate_xy = None
                self._lock_confirmed = False
                self._bigmap_holding = False
                self._last_failed_big_thumb = None
                self._last_failed_global_thumb = None
                self._global_candidate_xy = None
                self._state = "idle"
                self._make_pose(self._last_pose.timestamp)
            elif action == "recalibrate_scale":
                self._scale = None
                self._last_mini_thumb = None
                self._calibrate_misses = 0
                if self._state == "tracking":
                    self._state = "calibrating"
                self._make_pose(self._last_pose.timestamp)

    def _call_calibrate(self, minimap_bgr: np.ndarray) -> Any:
        hint = self._map_rot_deg if self._mode == "rotating" else self._heading
        try:
            return self._mini.calibrate(
                minimap_bgr, self._x, self._y, mode=self._configured_mode, hint_heading=hint
            )
        except TypeError:
            return self._mini.calibrate(minimap_bgr, self._x, self._y)

    def _call_track(self, minimap_bgr: np.ndarray) -> Any:
        allow_auto = self._configured_mode == "auto"
        try:
            return self._mini.track(
                minimap_bgr,
                self._x,
                self._y,
                scale=self._scale,
                mode=self._mode,
                prev_heading=self._heading,
                prev_map_rot=self._map_rot_deg,
                allow_auto_rotate=allow_auto,
            )
        except TypeError:
            return self._mini.track(
                minimap_bgr,
                self._x,
                self._y,
                scale=self._scale,
                mode=self._mode,
                prev_heading=self._heading,
            )

    def _try_global_minimap_lock(self, minimap_bgr: np.ndarray, now_ms: int) -> bool:
        """在 idle/lost/calibrating 状态下尝试免按 M 键直接用小地图全图锁点（支持传送后自动找回）。"""
        locate_fn = getattr(self._mini, "locate_global", None)
        if not callable(locate_fn):
            return False

        mini_thumb = _gray_thumb(minimap_bgr, (48, 48))
        thumb_diff = (
            float(np.mean(cv2.absdiff(mini_thumb, self._last_failed_global_thumb)))
            if (mini_thumb is not None and self._last_failed_global_thumb is not None)
            else None
        )
        # 若画面与上次失败帧几乎完全静止（< 0.8），直接跳过；
        # 若发生大幅场景切换（>= 12.0，例如传送加载画面刚结束切回游戏），缩短冷却到 300ms 立即抢锁
        if thumb_diff is not None and thumb_diff < 0.8:
            return False
        cooldown_ms = 300 if (thumb_diff is not None and thumb_diff >= 12.0) else 1200
        if self._last_global_mini_ms >= 0 and (now_ms - self._last_global_mini_ms) < cooldown_ms:
            return False

        self._last_global_mini_ms = now_ms
        gm = locate_fn(minimap_bgr, scale=self._scale, mode=self._configured_mode)
        if gm is None or not getattr(gm, "matched", False):
            self._global_candidate_xy = None
            if mini_thumb is not None:
                self._last_failed_global_thumb = mini_thumb
            return False

        self._last_failed_global_thumb = None
        # 超高置信度且全图唯一峰（conf>=0.68 且 margin>=0.14）直接单帧秒锁；
        # 中等置信度要求连续 2 帧坐标一致（< 55px）再锁定，严防过场/室内误锁
        high_conf_instant = float(gm.confidence) >= 0.68 and float(getattr(gm, "margin", 0.0)) >= 0.14
        confirmed = high_conf_instant
        if not confirmed:
            if self._global_candidate_xy is not None:
                dist = math.hypot(gm.map_x - self._global_candidate_xy[0], gm.map_y - self._global_candidate_xy[1])
                if dist < 55.0:
                    confirmed = True
            if not confirmed:
                self._global_candidate_xy = (gm.map_x, gm.map_y)
                # 允许下一帧快速完成第 2 帧复核，不等满 1.2s
                self._last_global_mini_ms = now_ms - 950
                return False

        prev_scale = self._scale
        self._global_candidate_xy = None
        self._x = float(gm.map_x)
        self._y = float(gm.map_y)
        self._scale = float(gm.scale)
        self._mode = "rotating" if gm.mode == "rotating" else "north_up"
        self._map_rot_deg = float(getattr(gm, "map_rot_deg", 0.0) % 360.0) if self._mode == "rotating" else 0.0
        self._zero_rot_streak = 0
        if getattr(gm, "heading_deg", None) is not None:
            self._heading = float(gm.heading_deg % 360.0)
            self._has_heading = True
        self._confidence = float(gm.confidence)
        self._miss_count = 0
        self._calibrate_misses = 0
        self._bigmap_holding = False
        self._manual_bigmap_requested = False
        self._last_mini_thumb = mini_thumb
        self._state = "tracking"
        if self._on_scale_calibrated and (prev_scale is None or abs(prev_scale - self._scale) > 0.03):
            self._on_scale_calibrated(self._scale, self._mode)
        return True

    def _try_calibrate_and_track(self, minimap_bgr: np.ndarray, now_ms: int | None = None) -> None:
        cal = self._call_calibrate(minimap_bgr)
        if cal is not None and cal.success:
            self._scale = cal.scale
            self._mode = "rotating" if cal.mode == "rotating" else "north_up"
            self._map_rot_deg = float(getattr(cal, "map_rot_deg", 0.0) % 360.0) if self._mode == "rotating" else 0.0
            self._zero_rot_streak = 0
            self._x = cal.map_x
            self._y = cal.map_y
            if getattr(cal, "heading_deg", None) is not None:
                self._heading = cal.heading_deg
                self._has_heading = True
            self._confidence = cal.confidence
            self._miss_count = 0
            self._calibrate_misses = 0
            self._bigmap_holding = False
            self._last_mini_thumb = None
            self._state = "tracking"
            if self._on_scale_calibrated:
                self._on_scale_calibrated(cal.scale, self._mode)
            return

        if self._scale is not None:
            res = self._call_track(minimap_bgr)
            if res.valid:
                self._x = res.map_x
                self._y = res.map_y
                res_mode = getattr(res, "used_mode", self._mode)
                if self._configured_mode == "auto" and res_mode in ("north_up", "rotating"):
                    self._mode = res_mode
                self._map_rot_deg = (
                    float(getattr(res, "map_rot_deg", self._map_rot_deg) % 360.0)
                    if self._mode == "rotating"
                    else 0.0
                )
                self._zero_rot_streak = 0
                if res.heading_deg is not None:
                    self._heading = res.heading_deg
                    self._has_heading = True
                self._confidence = res.confidence
                self._miss_count = 0
                self._calibrate_misses = 0
                self._bigmap_holding = False
                self._last_mini_thumb = None
                self._state = "tracking"
                return

        # 局部标定失败：可能是点击大地图传送后进入了加载黑屏，或落地位置已远离传送前旧锚点
        self._calibrate_misses += 1
        self._state = "calibrating"
        self._confidence = cal.confidence if cal is not None else 0.0
        # 连续 2 帧局部标定失败即放行全图直接锁点；超过 5 帧（如加载过场中）转为 lost 以便加载结束后立即恢复
        if now_ms is not None and self._calibrate_misses >= 2:
            if self._try_global_minimap_lock(minimap_bgr, now_ms):
                return
        if self._calibrate_misses >= 5:
            self._state = "lost"
            self._miss_count = 5
            self._last_failed_global_thumb = None

    def step(
        self,
        full_frame_bgr: np.ndarray | None,
        minimap_bgr: np.ndarray | None,
        now_ms: int,
    ) -> PoseMessage:
        with self._lock:
            if self._state == "paused":
                return self._make_pose(now_ms)

            # 1. Check big map when full_frame_bgr is provided.
            if full_frame_bgr is not None:
                skip_sift = False
                big_thumb: np.ndarray | None = None
                if self._state in ("idle", "lost") and not self._manual_bigmap_requested:
                    big_thumb = _gray_thumb(full_frame_bgr, (160, 90))
                    if (
                        big_thumb is not None
                        and self._last_failed_big_thumb is not None
                        and float(np.mean(cv2.absdiff(big_thumb, self._last_failed_big_thumb))) < 1.8
                    ):
                        skip_sift = True

                if not skip_sift:
                    allow_fallback = (
                        self._state in ("idle", "lost", "locking") or self._manual_bigmap_requested
                    )
                    bm = self._big.match_frame(full_frame_bgr, allow_center_fallback=allow_fallback)

                    if bm.matched:
                        self._last_failed_big_thumb = None
                        self._bigmap_holding = False
                        self._confidence = min(1.0, bm.inliers / 80.0)
                        if self._state != "locking":
                            self._pre_lock_state = self._state
                            self._pre_lock_xy = (self._x, self._y)

                        if self._candidate_xy is not None:
                            dist = math.hypot(bm.map_x - self._candidate_xy[0], bm.map_y - self._candidate_xy[1])
                            if dist < 25.0:
                                self._x = (bm.map_x + self._candidate_xy[0]) * 0.5
                                self._y = (bm.map_y + self._candidate_xy[1]) * 0.5
                                self._lock_confirmed = True
                                self._manual_bigmap_requested = False
                                self._miss_count = 0
                            else:
                                self._candidate_xy = (bm.map_x, bm.map_y)
                                self._lock_confirmed = False
                        else:
                            self._candidate_xy = (bm.map_x, bm.map_y)
                            if self._pre_lock_state == "idle":
                                self._x = bm.map_x
                                self._y = bm.map_y
                            self._lock_confirmed = False
                        self._state = "locking"
                        return self._make_pose(now_ms)

                    # Big map is visibly open and panned away (no player icon) while tracking:
                    if getattr(bm, "bigmap_visible", False) and self._state == "tracking":
                        self._bigmap_holding = True
                        self._miss_count = 0
                        return self._make_pose(now_ms)

                    self._bigmap_holding = False
                    if self._state in ("idle", "lost") and big_thumb is not None:
                        self._last_failed_big_thumb = big_thumb

                    # Big map closed while in locking state.
                    if self._state == "locking":
                        if self._lock_confirmed and minimap_bgr is not None:
                            self._candidate_xy = None
                            self._lock_confirmed = False
                            self._calibrate_misses = 0
                            self._try_calibrate_and_track(minimap_bgr, now_ms=now_ms)
                            return self._make_pose(now_ms)
                        self._candidate_xy = None
                        self._lock_confirmed = False
                        self._state = self._pre_lock_state
                        self._x, self._y = self._pre_lock_xy
                        return self._make_pose(now_ms)

            # 2. If waiting for minimap calibration after lock.
            if self._state == "calibrating":
                if minimap_bgr is not None:
                    self._try_calibrate_and_track(minimap_bgr, now_ms=now_ms)
                return self._make_pose(now_ms)

            # 3. Local minimap tracking (also supports passive recovery from LOST outdoors).
            if self._state in ("tracking", "lost") and minimap_bgr is not None and self._scale is not None:
                # Skip template matching when player is stationary (identical minimap crop).
                mini_thumb = _gray_thumb(minimap_bgr, (48, 48)) if self._state == "tracking" else None
                if (
                    self._state == "tracking"
                    and self._miss_count == 0
                    and mini_thumb is not None
                    and self._last_mini_thumb is not None
                    and float(np.mean(cv2.absdiff(mini_thumb, self._last_mini_thumb))) < 1.8
                ):
                    # 玩家原地转身（含固定朝北与镜头静止时的旋转模式）时跳过模板匹配但轻量刷新中心朝向
                    est_fn = getattr(self._mini, "estimate_heading", None)
                    if callable(est_fn):
                        try:
                            still_heading = est_fn(
                                minimap_bgr,
                                self._x,
                                self._y,
                                self._scale,
                                mode=self._mode,
                                map_rot_deg=self._map_rot_deg,
                            )
                        except TypeError:
                            still_heading = est_fn(minimap_bgr, self._x, self._y, self._scale)
                    elif self._mode == "north_up":
                        still_heading = extract_center_heading(minimap_bgr)
                    else:
                        still_heading = None
                    if still_heading is not None:
                        self._update_heading(still_heading)
                    return self._make_pose(now_ms)

                res = self._call_track(minimap_bgr)
                if res.valid:
                    jump = math.hypot(res.map_x - self._x, res.map_y - self._y)
                    if jump > self._cfg.max_jump_px:
                        self._confidence = 0.0
                        self._last_mini_thumb = None
                        self._miss_count += 1
                        if self._miss_count >= 5:
                            self._state = "lost"
                            if not self._manual_bigmap_requested:
                                self._try_global_minimap_lock(minimap_bgr, now_ms)
                        return self._make_pose(now_ms)

                    prev_x, prev_y = self._x, self._y
                    alpha = self._cfg.ema_alpha
                    if self._state == "lost":
                        self._x = res.map_x
                        self._y = res.map_y
                        self._state = "tracking"
                    else:
                        self._x = (1.0 - alpha) * self._x + alpha * res.map_x
                        self._y = (1.0 - alpha) * self._y + alpha * res.map_y

                    res_mode = getattr(res, "used_mode", self._mode)
                    res_rot = float(getattr(res, "map_rot_deg", self._map_rot_deg) % 360.0)
                    if self._configured_mode == "auto" and res_mode in ("north_up", "rotating"):
                        if res_mode == "rotating":
                            self._mode = "rotating"
                            self._map_rot_deg = res_rot
                            # auto 模式下若画面连续多帧稳定保持正北 0° 而角色箭头自由转动，则自动切回 north_up 省算力
                            rot_off = min(res_rot, 360.0 - res_rot)
                            hdg_off = (
                                min(res.heading_deg % 360.0, 360.0 - res.heading_deg % 360.0)
                                if res.heading_deg is not None
                                else 0.0
                            )
                            if rot_off <= 4.0 and hdg_off >= 20.0:
                                self._zero_rot_streak += 1
                                if self._zero_rot_streak >= 15:
                                    self._mode = "north_up"
                                    self._map_rot_deg = 0.0
                                    self._zero_rot_streak = 0
                            else:
                                self._zero_rot_streak = 0
                        else:
                            self._mode = "north_up"
                            self._map_rot_deg = 0.0
                            self._zero_rot_streak = 0
                    elif self._mode == "rotating":
                        self._map_rot_deg = res_rot

                    if res.heading_deg is not None:
                        self._update_heading(res.heading_deg)
                    elif jump >= 4.0:
                        move_deg = math.degrees(math.atan2(res.map_x - prev_x, -(res.map_y - prev_y))) % 360.0
                        self._update_heading(move_deg, is_move_fallback=True)

                    self._confidence = res.confidence
                    self._miss_count = 0
                    self._last_mini_thumb = mini_thumb
                    return self._make_pose(now_ms)

                self._confidence = res.confidence
                self._last_mini_thumb = None
                self._miss_count += 1
                if self._miss_count >= 5:
                    self._state = "lost"
                # 丢锁状态下若局部追不上（如刚传送到其他区域），自动触发免 M 键全图找回
                if self._state == "lost" and not self._manual_bigmap_requested:
                    self._try_global_minimap_lock(minimap_bgr, now_ms)
                return self._make_pose(now_ms)

            # 4. 初始 idle 或缺少比例的 lost 状态：尝试免按 M 键直接用小地图全图锁点
            if (
                self._state in ("idle", "lost")
                and minimap_bgr is not None
                and not self._manual_bigmap_requested
            ):
                self._try_global_minimap_lock(minimap_bgr, now_ms)

            return self._make_pose(now_ms)
