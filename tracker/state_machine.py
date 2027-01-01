from __future__ import annotations

import math
import threading
from dataclasses import dataclass
from typing import Any, Callable

import cv2
import numpy as np

from tracker.config import AppConfig, px_to_leaflet
from tracker.minimap_tracker import MinimapCalibration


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
    p_rad = math.radians(prev_deg)
    n_rad = math.radians(new_deg)
    x = (1.0 - alpha) * math.cos(p_rad) + alpha * math.cos(n_rad)
    y = (1.0 - alpha) * math.sin(p_rad) + alpha * math.sin(n_rad)
    return float(math.degrees(math.atan2(y, x)) % 360.0)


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
        self._capture_generation = 0

        self._state: str = "idle"
        self._state_before_pause: str = "idle"
        self._pre_lock_state: str = "idle"
        self._pre_lock_xy: tuple[float, float] = (3072.0, 2048.0)

        self._x: float = 3072.0
        self._y: float = 2048.0
        # Recognition uses the most recent accepted raw map position; EMA is presentation only.
        self._raw_xy: tuple[float, float] = (self._x, self._y)
        self._pre_lock_raw_xy: tuple[float, float] = self._raw_xy
        self._raw_motion: tuple[float, float] | None = None
        self._raw_time_ms: int | None = None
        self._weak_motion_candidate: tuple[float, float, int] | None = None
        self._heading: float = 0.0
        self._has_heading: bool = False
        self._confidence: float = 0.0
        self._mode: str = config.minimap_mode
        self._scale: float | None = config.minimap_scale

        # Big-map lock confirmation buffer
        self._candidate_xy: tuple[float, float] | None = None
        self._candidate_has_icon = False
        self._fallback_anchor: tuple[float, float] | None = None
        self._fallback_match: MinimapCalibration | None = None
        self._fallback_attempts = 0
        self._lock_confirmed: bool = False
        self._manual_bigmap_requested: bool = False
        self._bigmap_holding: bool = False

        # CPU-saving frame-change thumbnails
        self._last_mini_thumb: np.ndarray | None = None
        self._last_failed_big_thumb: np.ndarray | None = None

        # Consecutive miss counter
        self._miss_count: int = 0
        self._last_good_track_ms: int | None = None
        self._last_wide_recovery_ms: int | None = None
        self._wide_recovery_candidate: tuple[float, float] | None = None
        self._last_pose: PoseMessage = self._make_pose(0)

    @property
    def capture_generation(self) -> int:
        with self._lock:
            return self._capture_generation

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

    def effective_track_hz(self, configured_hz: float) -> float:
        # Eco stays at the configured rate when healthy. Acquisition is brief
        # and needs enough actual frames to validate a tentative map anchor.
        with self._lock:
            if self._state in ("locking", "calibrating"):
                return max(float(configured_hz), 4.0)
            return float(configured_hz)

    def wants_bigmap_frame(self, elapsed_since_last_big: float) -> bool:
        """Decide whether a full-screen big-map grab is needed now (avoids SIFT during healthy tracking)."""
        with self._lock:
            if self._state == "paused":
                return False
            if self._manual_bigmap_requested:
                return elapsed_since_last_big >= 0.35
            if self._state == "locking":
                return elapsed_since_last_big >= 0.35
            if self._state == "tracking":
                # Zero full-screen grabs while minimap tracks cleanly; check immediately once minimap drops.
                if self._bigmap_holding:
                    return elapsed_since_last_big >= 0.35
                if self._miss_count >= 1:
                    return elapsed_since_last_big >= 0.35
                return False
            # idle / lost / calibrating: responsive 0.6s polling so pressing M locks promptly
            return elapsed_since_last_big >= 0.60

    def force_locked_for_test(self, x: float, y: float, heading: float = 0.0) -> None:
        """Helper for deterministic state-machine tests starting in TRACKING."""
        with self._lock:
            self._state = "tracking"
            self._x = float(x)
            self._y = float(y)
            self._raw_xy = (self._x, self._y)
            self._clear_motion()
            self._heading = float(heading)
            self._has_heading = True
            self._confidence = 0.9
            self._miss_count = 0
            self._bigmap_holding = False
            self._last_mini_thumb = None
            self._last_pose = self._make_pose(0)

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

    def _clear_motion(self) -> None:
        self._raw_motion = None
        self._raw_time_ms = None
        self._weak_motion_candidate = None

    def _motion_consistent(self, result: Any, now_ms: int) -> bool:
        # Only an already-moving, continuously observed trajectory may bridge
        # a short low-contrast gap. Do not relax the LOST/teleport guard.
        if self._state != "tracking" or self._raw_motion is None or self._raw_time_ms is None:
            return False
        dt = (now_ms - self._raw_time_ms) / 1000.0
        if not 0 < dt <= 1.8:
            return False
        vx, vy = self._raw_motion
        speed = math.hypot(vx, vy)
        dx, dy = result.map_x - self._raw_xy[0], result.map_y - self._raw_xy[1]
        distance = math.hypot(dx, dy)
        if speed < 8.0 or distance <= 0 or distance > self._cfg.max_jump_px:
            return False
        expected = speed * dt
        prediction_error = math.hypot(dx - vx * dt, dy - vy * dt)
        if ((dx * vx + dy * vy) / (distance * speed) < 0.45
                or prediction_error > max(24.0, expected * 1.25)
                or distance > expected * 2.0 + 15.0):
            return False
        if self._miss_count == 0:
            return prediction_error <= max(12.0, expected * 0.60) and distance <= expected * 1.5 + 8.0
        # After a missing frame, require two distinct temporally consistent
        # observations before bridging a weaker, larger displacement.
        prior = self._weak_motion_candidate
        self._weak_motion_candidate = (result.map_x, result.map_y, now_ms)
        if prior is None or not 0 < now_ms - prior[2] <= 600:
            return False
        ddx, ddy = result.map_x - prior[0], result.map_y - prior[1]
        progress = math.hypot(ddx, ddy)
        return (2.0 <= progress <= 40.0
                and (ddx * vx + ddy * vy) / (progress * speed) >= 0.30)

    def _reset_wide_recovery(self) -> None:
        self._last_wide_recovery_ms = None
        self._wide_recovery_candidate = None

    def handle_command(self, action: str) -> None:
        with self._lock:
            if action in ("toggle_pause", "lock_bigmap", "recalibrate_scale"):
                self._capture_generation += 1
                self._clear_motion()
                self._fallback_match = None
                self._confidence = 0.0
                self._reset_wide_recovery()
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
                self._candidate_has_icon = False
                self._fallback_anchor = None
                self._fallback_match = None
                self._fallback_attempts = 0
                self._lock_confirmed = False
                self._bigmap_holding = False
                self._last_failed_big_thumb = None
                self._state = "idle"
                self._make_pose(self._last_pose.timestamp)
            elif action == "recalibrate_scale":
                self._scale = None
                self._fallback_match = None
                self._last_mini_thumb = None
                self._last_failed_big_thumb = None
                self._confidence = 0.0
                self._miss_count = 0
                # Re-selecting the ROI while LOST previously left the state
                # permanently stuck: the local tracker requires a scale.
                if self._state in ("tracking", "lost"):
                    self._state = "calibrating"
                elif self._state == "paused" and self._state_before_pause in ("tracking", "lost"):
                    self._state_before_pause = "calibrating"
                elif (self._state == "locking" or
                      (self._state == "paused" and self._state_before_pause == "locking")) and self._pre_lock_state in ("tracking", "lost"):
                    self._pre_lock_state = "calibrating"
                self._make_pose(self._last_pose.timestamp)

    def _call_calibrate(self, minimap_bgr: np.ndarray) -> Any:
        ax, ay = self._fallback_anchor or (self._x, self._y)
        try:
            return self._mini.calibrate(
                minimap_bgr, ax, ay, mode=self._mode, hint_heading=self._heading
            )
        except TypeError:
            return self._mini.calibrate(minimap_bgr, ax, ay)

    def _try_calibrate_and_track(self, minimap_bgr: np.ndarray, now_ms: int = 0) -> None:
        if self._fallback_anchor is not None:
            ax, ay = self._fallback_anchor
            self._fallback_attempts += 1
            # When scale is already calibrated, NEVER run repeated 740ms brute-force multiscale
            # calibrate() loops — search directly around the anchor with known scale (~5ms).
            if self._fallback_match is not None:
                first = self._fallback_match
                r = self._mini.track(
                    minimap_bgr,
                    first.map_x,
                    first.map_y,
                    scale=first.scale,
                    mode=first.mode,
                    prev_heading=first.heading_deg,
                )
                cal = MinimapCalibration(
                    r.valid,
                    getattr(r, "used_scale", first.scale),
                    first.mode,
                    r.confidence,
                    r.map_x,
                    r.map_y,
                    r.heading_deg,
                )
            elif self._scale is not None and min(minimap_bgr.shape[:2]) >= 48:
                pixels = min(minimap_bgr.shape[:2])
                radius = min(420, max(240, math.ceil(pixels * self._scale * 0.54 + 220)))
                r = self._mini.track(
                    minimap_bgr,
                    ax,
                    ay,
                    scale=self._scale,
                    mode=self._mode,
                    prev_heading=self._heading,
                    search_radius=radius,
                )
                cal = MinimapCalibration(
                    r.valid,
                    getattr(r, "used_scale", self._scale),
                    self._mode,
                    r.confidence,
                    r.map_x,
                    r.map_y,
                    r.heading_deg,
                )
            else:
                cal = self._call_calibrate(minimap_bgr)

            if (
                cal is None
                or not cal.success
                or not math.isfinite(cal.confidence)
                or not math.isfinite(cal.map_x)
                or not math.isfinite(cal.map_y)
                or math.hypot(cal.map_x - ax, cal.map_y - ay) > 280.0
                or cal.confidence < self._cfg.confidence_threshold
            ):
                self._fallback_match = None
                self._state = "calibrating"
                self._confidence = 0.0
                if self._fallback_attempts >= 8:
                    self._fallback_anchor = None
                    self._fallback_attempts = 0
                    self._state = "lost" if self._scale is not None else "idle"
                    self._last_failed_big_thumb = None
                return

            # Strong direct match with known scale confirms immediately; borderline match confirms in 2 ticks.
            prior = self._fallback_match
            self._fallback_match = cal
            strong_direct = cal.confidence >= max(0.50, self._cfg.confidence_threshold + 0.06)
            if not strong_direct and (
                prior is None or math.hypot(cal.map_x - prior.map_x, cal.map_y - prior.map_y) > 36.0
            ):
                self._state = "calibrating"
                self._confidence = cal.confidence
                if self._fallback_attempts >= 8:
                    self._fallback_anchor = None
                    self._fallback_match = None
                    self._fallback_attempts = 0
                    self._state = "lost" if self._scale is not None else "idle"
                    self._last_failed_big_thumb = None
                return

            self._fallback_anchor = None
            self._fallback_match = None
            self._fallback_attempts = 0
        elif self._scale is not None:
            # Fast path when scale is already calibrated: try local track FIRST (~5ms) before
            # falling back to expensive 740ms multiscale calibrate().
            res = self._mini.track(
                minimap_bgr,
                self._x,
                self._y,
                scale=self._scale,
                mode=self._mode,
                prev_heading=self._heading,
                search_radius=240,
            )
            if res.valid:
                cal = MinimapCalibration(
                    True,
                    getattr(res, "used_scale", self._scale),
                    self._mode,
                    res.confidence,
                    res.map_x,
                    res.map_y,
                    res.heading_deg,
                )
            else:
                cal = self._call_calibrate(minimap_bgr)
        else:
            cal = self._call_calibrate(minimap_bgr)
        if cal is not None and cal.success:
            self._scale = cal.scale
            self._mode = cal.mode
            self._x = cal.map_x
            self._y = cal.map_y
            self._raw_xy = (self._x, self._y)
            self._clear_motion()
            if getattr(cal, "heading_deg", None) is not None:
                self._heading = cal.heading_deg
                self._has_heading = True
            self._confidence = cal.confidence
            self._miss_count = 0
            self._last_good_track_ms = now_ms if now_ms > 0 else None
            self._bigmap_holding = False
            self._last_mini_thumb = None
            self._state = "tracking"
            if self._on_scale_calibrated:
                self._on_scale_calibrated(cal.scale, cal.mode)
            return

        if self._scale is not None:
            res = self._mini.track(
                minimap_bgr,
                self._x,
                self._y,
                scale=self._scale,
                mode=self._mode,
                prev_heading=self._heading,
            )
            if res.valid:
                self._x = res.map_x
                self._y = res.map_y
                self._raw_xy = (self._x, self._y)
                self._clear_motion()
                if res.heading_deg is not None:
                    self._heading = res.heading_deg
                    self._has_heading = True
                self._confidence = res.confidence
                self._miss_count = 0
                self._last_good_track_ms = now_ms if now_ms > 0 else None
                self._bigmap_holding = False
                self._last_mini_thumb = None
                self._state = "tracking"
                return

        self._state = "calibrating"
        self._confidence = cal.confidence if cal is not None else 0.0

    def _try_wide_local_recovery(self, minimap_bgr: np.ndarray, now_ms: int) -> Any:
        """Recover bounded movement during an occlusion; never guess across the map.

        Only while LOST, and after the inexpensive normal search failed. An
        expanded window compensates for template width consuming most of the
        usual search radius. High confidence and two nearby confirmations are
        mandatory before changing the published pose. Healthy tracking is unchanged.
        """
        if (self._scale is None or not math.isfinite(self._scale) or self._scale <= 0
                or not math.isfinite(self._cfg.max_jump_px) or self._cfg.max_jump_px <= 0
                or min(minimap_bgr.shape[:2]) < 48):
            return None
        prior_ms = self._last_wide_recovery_ms
        age = None if prior_ms is None else now_ms - prior_ms
        if age is not None and 0 <= age < 500:
            return None
        if age is not None and (age < 0 or age > 4000):
            self._wide_recovery_candidate = None

        max_rec_jump = max(self._cfg.max_jump_px, 360.0)
        radius = min(560, math.ceil(max_rec_jump + min(minimap_bgr.shape[:2]) * self._scale * 0.54 + 4))
        if radius <= 160:
            return None
        self._last_wide_recovery_ms = now_ms
        result = self._mini.track(
            minimap_bgr, self._raw_xy[0], self._raw_xy[1], scale=self._scale, mode=self._mode,
            prev_heading=self._heading, search_radius=radius
        )
        if (not result.valid or not math.isfinite(result.confidence)
                or result.confidence < max(0.56, self._cfg.confidence_threshold + 0.14)
                or not math.isfinite(result.map_x) or not math.isfinite(result.map_y)
                or math.hypot(result.map_x - self._raw_xy[0], result.map_y - self._raw_xy[1]) > max_rec_jump):
            self._wide_recovery_candidate = None
            return None
        prior = self._wide_recovery_candidate
        self._wide_recovery_candidate = (result.map_x, result.map_y)
        if prior is not None and math.hypot(result.map_x - prior[0], result.map_y - prior[1]) <= 30.0:
            self._reset_wide_recovery()
            return result
        return None

    def step(
        self,
        full_frame_bgr: np.ndarray | None,
        minimap_bgr: np.ndarray | None,
        now_ms: int,
        frame_generation: int | None = None,
    ) -> PoseMessage:
        with self._lock:
            # A frame captured before a ROI/monitor/command change cannot
            # update the state or calibrate the newly selected region.
            if frame_generation is not None and frame_generation != self._capture_generation:
                return self._last_pose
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
                        self._state in ("idle", "lost")
                        or (self._state == "locking" and not self._candidate_has_icon)
                        or (self._state == "calibrating" and self._fallback_anchor is not None)
                        or self._manual_bigmap_requested
                    )
                    bm = self._big.match_frame(full_frame_bgr, allow_center_fallback=allow_fallback)

                    if bm.matched:
                        self._last_failed_big_thumb = None
                        self._bigmap_holding = False
                        # Map SIFT confidence describes alignment of the viewport,
                        # not proof that its center is the player. Until gameplay
                        # calibration succeeds, do not advertise a current position.
                        self._confidence = 0.0
                        if self._state != "locking":
                            self._reset_wide_recovery()
                            self._pre_lock_state = self._state
                            self._pre_lock_xy = (self._x, self._y)
                            self._pre_lock_raw_xy = self._raw_xy
                            self._clear_motion()
                            self._candidate_xy = None
                            self._candidate_has_icon = False
                            self._lock_confirmed = False
                            self._fallback_anchor = None
                            self._fallback_match = None

                        has_icon = bool(bm.player_icon_found)
                        if self._candidate_has_icon and not has_icon:
                            # Keep the actual icon candidate when its view is panned away.
                            self._state = "locking"
                            return self._make_pose(now_ms)
                        if has_icon and not self._candidate_has_icon:
                            self._candidate_xy = None
                            self._lock_confirmed = False
                            self._fallback_anchor = None
                            self._fallback_match = None
                        self._candidate_has_icon = has_icon
                        if self._lock_confirmed and not has_icon:
                            # Once a viewport-center hypothesis is confirmed as
                            # stationary, further map panning cannot reposition it.
                            self._state = "locking"
                            return self._make_pose(now_ms)
                        if has_icon:
                            # Golden player chevron was directly detected on the big map:
                            # confirm lock immediately on frame 1 (so quick M open/close works!),
                            # and refine by averaging if a 2nd frame arrives nearby.
                            if self._candidate_xy is not None:
                                dist = math.hypot(bm.map_x - self._candidate_xy[0], bm.map_y - self._candidate_xy[1])
                                if dist < 25.0:
                                    anchor = ((bm.map_x + self._candidate_xy[0]) * 0.5,
                                              (bm.map_y + self._candidate_xy[1]) * 0.5)
                                else:
                                    anchor = (bm.map_x, bm.map_y)
                            else:
                                anchor = (bm.map_x, bm.map_y)
                            self._candidate_xy = anchor
                            self._x, self._y = anchor
                            self._raw_xy = anchor
                            self._fallback_anchor = None
                            self._fallback_match = None
                            self._lock_confirmed = True
                            self._manual_bigmap_requested = False
                            self._miss_count = 0
                        else:
                            if self._candidate_xy is not None:
                                dist = math.hypot(bm.map_x - self._candidate_xy[0], bm.map_y - self._candidate_xy[1])
                                if dist < 25.0:
                                    anchor = ((bm.map_x + self._candidate_xy[0]) * 0.5,
                                              (bm.map_y + self._candidate_xy[1]) * 0.5)
                                    self._fallback_anchor = anchor
                                    self._fallback_match = None
                                    self._fallback_attempts = 0
                                    self._lock_confirmed = True
                                    self._manual_bigmap_requested = False
                                    self._miss_count = 0
                                else:
                                    self._candidate_xy = (bm.map_x, bm.map_y)
                                    self._lock_confirmed = False
                            else:
                                self._candidate_xy = (bm.map_x, bm.map_y)
                                self._lock_confirmed = False
                        self._state = "locking"
                        return self._make_pose(now_ms)

                    # Do not feed the big-map overlay to the minimap tracker.
                    if getattr(bm, "bigmap_visible", False) and self._state in ("tracking", "locking", "calibrating"):
                        self._bigmap_holding = True
                        self._clear_motion()
                        self._miss_count = 0
                        self._confidence = 0.0
                        self._last_mini_thumb = None
                        self._reset_wide_recovery()
                        return self._make_pose(now_ms)

                    self._bigmap_holding = False
                    if self._state in ("idle", "lost") and big_thumb is not None:
                        self._last_failed_big_thumb = big_thumb

                    # Big map closed while in locking state.
                    if self._state == "locking":
                        if (not self._lock_confirmed and self._candidate_xy is not None
                                and not self._candidate_has_icon):
                            # A single aligned viewport is enough to propose
                            # an anchor, never enough to publish a position.
                            # Two gameplay matches are still required below.
                            self._fallback_anchor = self._candidate_xy
                            self._fallback_match = None
                            self._fallback_attempts = 0
                            self._lock_confirmed = True
                        if self._lock_confirmed:
                            self._candidate_xy = None
                            self._lock_confirmed = False
                            # The game can hide the minimap during the close
                            # animation/loading screen. Keep the confirmed anchor
                            # and wait for the first usable minimap frame.
                            self._state = "calibrating"
                            self._confidence = 0.0
                            if minimap_bgr is not None and minimap_bgr.size > 0:
                                self._try_calibrate_and_track(minimap_bgr, now_ms)
                            return self._make_pose(now_ms)
                        self._candidate_xy = None
                        self._candidate_has_icon = False
                        self._fallback_anchor = None
                        self._fallback_match = None
                        self._lock_confirmed = False
                        self._state = self._pre_lock_state
                        self._x, self._y = self._pre_lock_xy
                        self._raw_xy = self._pre_lock_raw_xy
                        self._confidence = 0.0
                        return self._make_pose(now_ms)

            # Full-screen checks are intentionally throttled. Between them
            # hold the pose until a new full frame confirms the big map closed.
            if self._bigmap_holding:
                return self._make_pose(now_ms)

            # 2. If waiting for minimap calibration after lock.
            if self._state == "calibrating":
                if minimap_bgr is not None:
                    self._try_calibrate_and_track(minimap_bgr, now_ms)
                return self._make_pose(now_ms)

            # A missing frame cannot certify the last known position as current.
            if self._state in ("tracking", "lost") and (minimap_bgr is None or minimap_bgr.size == 0):
                self._confidence = 0.0
                self._last_mini_thumb = None
                self._miss_count += 1
                if self._miss_count >= 5 and (
                    self._last_good_track_ms is None or now_ms - self._last_good_track_ms >= 1800
                ):
                    self._state = "lost"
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
                    self._last_good_track_ms = now_ms
                    return self._make_pose(now_ms)

                res = self._mini.track(
                    minimap_bgr,
                    self._raw_xy[0],
                    self._raw_xy[1],
                    scale=self._scale,
                    mode=self._mode,
                    prev_heading=self._heading,
                )
                valid = (res.valid and math.isfinite(res.confidence)
                         and math.isfinite(res.map_x) and math.isfinite(res.map_y)
                         and 0 <= res.map_x <= 6144 and 0 <= res.map_y <= 4096)
                from_wide_recovery = False
                if valid:
                    # In LOST state require a modestly higher confidence than base threshold
                    # to avoid false terrain locks, without blocking normal outdoor tracking.
                    if self._state == "lost" and res.confidence < max(0.46, self._cfg.confidence_threshold + 0.04):
                        valid = False
                if not valid and self._state == "lost":
                    recovered = self._try_wide_local_recovery(minimap_bgr, now_ms)
                    if recovered is not None:
                        res = recovered
                        valid = True
                        from_wide_recovery = True
                if valid:
                    jump = math.hypot(res.map_x - self._raw_xy[0], res.map_y - self._raw_xy[1])
                    if not from_wide_recovery and jump > self._cfg.max_jump_px:
                        self._confidence = 0.0
                        self._last_mini_thumb = None
                        self._miss_count += 1
                        if self._miss_count >= 5 and (
                            self._last_good_track_ms is None or now_ms - self._last_good_track_ms >= 1800
                        ):
                            self._state = "lost"
                        return self._make_pose(now_ms)

                    self._reset_wide_recovery()
                    # The tracker already tests +/-8% when zoom changes.
                    # Keep a high-confidence nearby scale for this session;
                    # do not persist it or chase low-confidence noise.
                    used_scale = getattr(res, "used_scale", self._scale)
                    if (res.confidence >= max(0.72, self._cfg.confidence_threshold + 0.20)
                            and used_scale is not None and math.isfinite(used_scale)
                            and 0.45 <= used_scale <= 3.20
                            and self._scale is not None and self._scale > 0
                            and 0.919 <= used_scale / self._scale <= 1.081):
                        if abs(used_scale - self._scale) > 1e-6:
                            self._scale = float(used_scale)
                    prev_x, prev_y = self._raw_xy
                    dt = None if self._raw_time_ms is None else (now_ms - self._raw_time_ms) / 1000.0
                    if self._state == "tracking" and dt is not None and 0.08 <= dt <= 1.8:
                        vx, vy = (res.map_x - prev_x) / dt, (res.map_y - prev_y) / dt
                        if self._raw_motion is not None:
                            vx = 0.55 * self._raw_motion[0] + 0.45 * vx
                            vy = 0.55 * self._raw_motion[1] + 0.45 * vy
                        self._raw_motion = (vx, vy)
                    else:
                        self._raw_motion = None
                    self._raw_time_ms = now_ms
                    self._weak_motion_candidate = None
                    self._raw_xy = (float(res.map_x), float(res.map_y))
                    alpha = self._cfg.ema_alpha
                    if self._state == "lost":
                        self._x = res.map_x
                        self._y = res.map_y
                        self._state = "tracking"
                    else:
                        self._x = (1.0 - alpha) * self._x + alpha * res.map_x
                        self._y = (1.0 - alpha) * self._y + alpha * res.map_y

                    if res.heading_deg is not None:
                        if not self._has_heading:
                            self._heading = res.heading_deg
                            self._has_heading = True
                        else:
                            self._heading = _smooth_angle_deg(self._heading, res.heading_deg, alpha=0.5)
                    elif jump >= 4.0:
                        move_deg = math.degrees(math.atan2(res.map_x - prev_x, -(res.map_y - prev_y))) % 360.0
                        if not self._has_heading:
                            self._heading = move_deg
                            self._has_heading = True
                        else:
                            self._heading = _smooth_angle_deg(self._heading, move_deg, alpha=0.4)

                    self._confidence = res.confidence
                    self._miss_count = 0
                    self._last_good_track_ms = now_ms
                    self._last_mini_thumb = mini_thumb
                    return self._make_pose(now_ms)

                self._confidence = 0.0
                self._last_mini_thumb = None
                self._miss_count += 1
                if self._miss_count >= 5 and (
                    self._last_good_track_ms is None or now_ms - self._last_good_track_ms >= 1800
                ):
                    self._state = "lost"
                return self._make_pose(now_ms)

            return self._make_pose(now_ms)

