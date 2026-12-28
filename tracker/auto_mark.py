from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import math
from pathlib import Path
import threading
import time
from typing import Any

import cv2
import numpy as np

from tracker.config import RoiRect, clamp_roi

DEFAULT_TEMPLATES_DIR = Path(__file__).parent / "assets" / "loot_templates"
CANONICAL_HEIGHT = 1080.0


@dataclass(frozen=True)
class ChestMarker:
    id: str
    name: str
    x: float
    y: float
    region: str = ""
    sub_category: str = ""


@dataclass(frozen=True)
class LootDetection:
    detected: bool
    crystal_score: float = 0.0
    secondary_score: float = 0.0
    secondary_kind: str = ""


@dataclass(frozen=True)
class AutoMarkEvent:
    marker_id: str
    name: str
    region: str
    distance_px: float
    timestamp: float
    mode: str = "auto"  # "auto" (already marked) or "confirm" (asks user first)
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "marker_id": self.marker_id,
            "name": self.name,
            "region": self.region,
            "distance_px": round(self.distance_px, 1),
            "timestamp": self.timestamp,
            "mode": self.mode,
            "reason": self.reason,
        }


def default_loot_roi(mon_w: int, mon_h: int) -> RoiRect:
    """Right-anchored height-scaled ROI covering the vertical loot reward icon column.

    Works on 16:9 (1080p/1440p/2160p) and ultrawide 21:9 monitors without OCR.
    """
    x0 = max(0, mon_w - int(round(mon_h * 0.30)))
    x1 = max(x0 + 32, mon_w - int(round(mon_h * 0.20)))
    y0 = int(round(mon_h * 0.28))
    y1 = int(round(mon_h * 0.64))
    return clamp_roi(RoiRect(x=x0, y=y0, width=x1 - x0, height=y1 - y0), mon_w, mon_h)


class LootToastDetector:
    """Ultra-lightweight pure-CV detector for Silver Palace chest reward toasts.

    Matches the co-occurrence of vertically aligned 反应釜晶体 (crystal) +
    声望 (reputation) or 盎司 (ounce) icons in the right-side loot column.
    """

    def __init__(
        self,
        templates_dir: Path | None = None,
        crystal_threshold: float = 0.76,
        secondary_threshold: float = 0.74,
    ) -> None:
        self._dir = Path(templates_dir) if templates_dir else DEFAULT_TEMPLATES_DIR
        self._crystal_th = float(crystal_threshold)
        self._secondary_th = float(secondary_threshold)
        self._templates: dict[str, np.ndarray] = {}
        self._load_templates()

    def _load_templates(self) -> None:
        for name in ("crystal", "ounce", "reputation"):
            p = self._dir / f"{name}.png"
            if not p.exists():
                continue
            buf = np.fromfile(str(p), dtype=np.uint8)
            img = cv2.imdecode(buf, cv2.IMREAD_COLOR)
            if img is not None and img.size > 0:
                self._templates[name] = img

    @property
    def ready(self) -> bool:
        return "crystal" in self._templates and (
            "reputation" in self._templates or "ounce" in self._templates
        )

    def detect_from_roi(self, loot_roi_bgr: np.ndarray, source_height: int) -> LootDetection:
        if not self.ready or loot_roi_bgr is None or loot_roi_bgr.size == 0 or source_height <= 0:
            return LootDetection(False)

        scale = CANONICAL_HEIGHT / float(source_height)
        rh, rw = loot_roi_bgr.shape[:2]
        tw = max(36, int(round(rw * scale)))
        th = max(40, int(round(rh * scale)))
        if abs(scale - 1.0) > 0.02:
            interp = cv2.INTER_AREA if scale < 1.0 else cv2.INTER_LINEAR
            roi = cv2.resize(loot_roi_bgr, (tw, th), interpolation=interp)
        else:
            roi = loot_roi_bgr

        crystal_tmpl = self._templates["crystal"]
        if roi.shape[0] < crystal_tmpl.shape[0] or roi.shape[1] < crystal_tmpl.shape[1]:
            return LootDetection(False)

        res_c = cv2.matchTemplate(roi, crystal_tmpl, cv2.TM_CCOEFF_NORMED)
        _, c_score, _, c_loc = cv2.minMaxLoc(res_c)
        c_score = float(c_score)
        if c_score < self._crystal_th:
            return LootDetection(False, crystal_score=c_score)

        best_sec = 0.0
        best_kind = ""
        aligned_hit = False
        c_x, c_y = c_loc
        for kind in ("reputation", "ounce"):
            tmpl = self._templates.get(kind)
            if tmpl is None or roi.shape[0] < tmpl.shape[0] or roi.shape[1] < tmpl.shape[1]:
                continue
            res_s = cv2.matchTemplate(roi, tmpl, cv2.TM_CCOEFF_NORMED)
            _, s_score, _, s_loc = cv2.minMaxLoc(res_s)
            s_score = float(s_score)
            if s_score > best_sec:
                best_sec = s_score
                best_kind = kind
            if (
                s_score >= self._secondary_th
                and abs(s_loc[0] - c_x) <= 7
                and abs(s_loc[1] - c_y) >= 22
            ):
                aligned_hit = True

        return LootDetection(
            detected=aligned_hit,
            crystal_score=c_score,
            secondary_score=best_sec,
            secondary_kind=best_kind,
        )

    def detect_from_full(self, full_bgr: np.ndarray) -> LootDetection:
        if full_bgr is None or full_bgr.size == 0:
            return LootDetection(False)
        h, w = full_bgr.shape[:2]
        roi_rect = default_loot_roi(w, h)
        crop = full_bgr[
            roi_rect.y : roi_rect.y + roi_rect.height,
            roi_rect.x : roi_rect.x + roi_rect.width,
        ]
        return self.detect_from_roi(crop, source_height=h)


class AutoChestMarker:
    """Conservative two-tier pure-CV chest auto-marker.

    - High confidence (actively tracking, no recent loss, confidence >= min_auto_conf,
      unambiguous nearest chest within `auto_radius_px`): directly marks (`mode="auto"`)
      and supports instant 1-click Undo.
    - Conservative fallback (tracking lost/recently lost, borderline confidence,
      outer radius `auto_radius_px..confirm_radius_px`, or two closely stacked chests):
      returns `mode="confirm"` so the UI asks the user before marking!
    """

    def __init__(
        self,
        detector: LootToastDetector | None = None,
        enabled: bool = True,
        confirm_frames: int = 2,
        cooldown_sec: float = 7.0,
        lag_sec: float = 1.6,
        auto_radius_px: float = 48.0,
        confirm_radius_px: float = 115.0,
        min_auto_confidence: float = 0.50,
        recent_loss_grace_sec: float = 5.0,
        max_pose_age_sec: float = 25.0,
        ambiguous_gap_px: float = 14.0,
    ) -> None:
        self._lock = threading.RLock()
        self._detector = detector or LootToastDetector()
        self._enabled = bool(enabled)
        self._confirm_frames = max(1, int(confirm_frames))
        self._cooldown_sec = float(cooldown_sec)
        self._lag_sec = float(lag_sec)
        self._auto_radius_px = float(auto_radius_px)
        self._confirm_radius_px = float(confirm_radius_px)
        self._min_auto_confidence = float(min_auto_confidence)
        self._recent_loss_grace_sec = float(recent_loss_grace_sec)
        self._max_pose_age_sec = float(max_pose_age_sec)
        self._ambiguous_gap_px = float(ambiguous_gap_px)

        # Ring buffer of valid tracked poses: (t_sec, x, y, confidence)
        self._poses: deque[tuple[float, float, float, float]] = deque(maxlen=60)
        self._last_lost_ts: float = -999.0
        self._consecutive_hits = 0
        self._last_trigger_ts = -999.0
        self._undo_stack: deque[AutoMarkEvent] = deque(maxlen=25)
        self._pending_confirm: AutoMarkEvent | None = None
        self._total_marked = 0
        self._last_event: AutoMarkEvent | None = None

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    @property
    def detector_ready(self) -> bool:
        return self._detector.ready

    def set_enabled(self, enabled: bool) -> bool:
        with self._lock:
            self._enabled = bool(enabled)
            if not self._enabled:
                self._consecutive_hits = 0
                self._pending_confirm = None
            return self._enabled

    def has_recent_pose(self, t_now: float) -> bool:
        with self._lock:
            return bool(self._poses) and (t_now - self._poses[-1][0]) <= self._max_pose_age_sec

    def _resolve_anchor(self, t_now: float) -> tuple[tuple[float, float, float], list[tuple[float, float]]] | None:
        if not self._poses:
            return None
        latest_t = self._poses[-1][0]
        if (t_now - latest_t) > self._max_pose_age_sec:
            return None
        target_t = t_now - self._lag_sec
        best = min(self._poses, key=lambda p: abs(p[0] - target_t))
        anchors: list[tuple[float, float]] = [(best[1], best[2])]
        for pt, px, py, _ in self._poses:
            if (t_now - 3.0) <= pt <= (t_now - 0.6):
                anchors.append((px, py))
        anchors.append((self._poses[-1][1], self._poses[-1][2]))
        return ((best[1], best[2], best[3]), anchors)

    def _rank_candidates(
        self,
        t_now: float,
        chests: list[ChestMarker],
        collected_ids: set[str],
    ) -> tuple[list[tuple[ChestMarker, float]], float] | None:
        resolved = self._resolve_anchor(t_now)
        if resolved is None or not chests:
            return None
        (ax0, ay0, anchor_conf), anchors = resolved

        # Primary ranking against lagged open-chest anchor (t - 1.6s)
        ranked_primary: list[tuple[ChestMarker, float]] = []
        for ch in chests:
            if ch.id in collected_ids:
                continue
            d = math.hypot(ch.x - ax0, ch.y - ay0)
            if d <= self._confirm_radius_px:
                ranked_primary.append((ch, d))
        ranked_primary.sort(key=lambda item: item[1])
        if ranked_primary:
            return (ranked_primary, anchor_conf)

        # Fallback against recent trajectory window
        ranked_win: list[tuple[ChestMarker, float]] = []
        for ch in chests:
            if ch.id in collected_ids:
                continue
            d_min = min(math.hypot(ch.x - ax, ch.y - ay) for ax, ay in anchors)
            if d_min <= self._confirm_radius_px:
                ranked_win.append((ch, d_min))
        ranked_win.sort(key=lambda item: item[1])
        return (ranked_win, anchor_conf) if ranked_win else None

    def process_tick(
        self,
        t_now: float,
        pose_state: str,
        pose_x: float,
        pose_y: float,
        pose_confidence: float,
        loot_roi_bgr: np.ndarray | None,
        source_height: int,
        chests: list[ChestMarker],
        collected_ids: set[str],
    ) -> AutoMarkEvent | None:
        """Process one tracker tick; returns AutoMarkEvent (mode='auto' or 'confirm') or None."""
        with self._lock:
            if pose_state == "tracking":
                self._poses.append((float(t_now), float(pose_x), float(pose_y), float(pose_confidence)))
            elif pose_state == "lost":
                self._last_lost_ts = float(t_now)

            if not self._enabled or not self._detector.ready:
                self._consecutive_hits = 0
                return None
            if pose_state not in ("tracking", "lost"):
                self._consecutive_hits = 0
                return None
            if not self.has_recent_pose(t_now):
                self._consecutive_hits = 0
                return None
            if loot_roi_bgr is None or loot_roi_bgr.size == 0:
                self._consecutive_hits = 0
                return None
            if (t_now - self._last_trigger_ts) < self._cooldown_sec:
                self._consecutive_hits = 0
                return None

            det = self._detector.detect_from_roi(loot_roi_bgr, source_height=source_height)
            if not det.detected:
                self._consecutive_hits = 0
                return None

            self._consecutive_hits += 1
            if self._consecutive_hits < self._confirm_frames:
                return None

            self._consecutive_hits = 0
            self._last_trigger_ts = float(t_now)

            ranked_res = self._rank_candidates(t_now, chests, collected_ids)
            if ranked_res is None:
                return None
            candidates, anchor_conf = ranked_res
            chest, dist = candidates[0]

            # Decide conservative mode: auto-mark vs ask user to confirm
            confirm_reason = ""
            if pose_state == "lost":
                confirm_reason = "当前位置已丢失（按最后位置推断）"
            elif (t_now - self._last_lost_ts) <= self._recent_loss_grace_sec:
                confirm_reason = "刚恢复定位，请确认是否为该点位"
            elif (not math.isfinite(pose_confidence) or pose_confidence < self._min_auto_confidence
                  or anchor_conf < self._min_auto_confidence):
                confirm_reason = "当前定位置信度偏低"
            elif dist > self._auto_radius_px:
                confirm_reason = f"点位距离稍远（{int(round(dist))}px）"
            elif len(candidates) >= 2 and (candidates[1][1] - dist) < self._ambiguous_gap_px:
                confirm_reason = "附近存在相邻/上下层多个点位"

            if confirm_reason:
                ev = AutoMarkEvent(
                    marker_id=chest.id,
                    name=chest.name or "宝箱",
                    region=chest.region,
                    distance_px=dist,
                    timestamp=time.time(),
                    mode="confirm",
                    reason=confirm_reason,
                )
                self._pending_confirm = ev
                return ev

            ev = AutoMarkEvent(
                marker_id=chest.id,
                name=chest.name or "宝箱",
                region=chest.region,
                distance_px=dist,
                timestamp=time.time(),
                mode="auto",
                reason="",
            )
            self._pending_confirm = None
            self._undo_stack.append(ev)
            self._total_marked += 1
            self._last_event = ev
            return ev

    def confirm_pending(self, marker_id: str | None = None) -> AutoMarkEvent | None:
        """Accept a pending confirmation candidate and push it onto the Undo stack."""
        with self._lock:
            cand = self._pending_confirm
            if cand is None:
                return None
            if marker_id and cand.marker_id != marker_id:
                return None
            self._pending_confirm = None
            confirmed = AutoMarkEvent(
                marker_id=cand.marker_id,
                name=cand.name,
                region=cand.region,
                distance_px=cand.distance_px,
                timestamp=time.time(),
                mode="auto",
                reason="已手动确认",
            )
            self._undo_stack.append(confirmed)
            self._total_marked += 1
            self._last_event = confirmed
            return confirmed

    def dismiss_pending(self, marker_id: str | None = None) -> bool:
        with self._lock:
            if self._pending_confirm is None:
                return False
            if marker_id and self._pending_confirm.marker_id != marker_id:
                return False
            self._pending_confirm = None
            return True

    def peek_undo(self) -> AutoMarkEvent | None:
        with self._lock:
            return self._undo_stack[-1] if self._undo_stack else None

    def pop_undo(self) -> AutoMarkEvent | None:
        with self._lock:
            if not self._undo_stack:
                return None
            ev = self._undo_stack.pop()
            self._total_marked = max(0, self._total_marked - 1)
            self._last_event = self._undo_stack[-1] if self._undo_stack else None
            return ev

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "enabled": self._enabled,
                "ready": self._detector.ready,
                "count": self._total_marked,
                "can_undo": len(self._undo_stack) > 0,
                "last_event": self._last_event.to_dict() if self._last_event else None,
                "pending_confirm": self._pending_confirm.to_dict() if self._pending_confirm else None,
                "history": [ev.to_dict() for ev in reversed(self._undo_stack)],
            }
