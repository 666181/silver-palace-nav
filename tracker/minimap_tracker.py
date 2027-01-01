from __future__ import annotations

import math
from dataclasses import dataclass
from functools import lru_cache

import cv2
import numpy as np

from tracker.map_assets import MAP_HEIGHT, MAP_WIDTH, MapAssets, compute_edge_map


@dataclass(frozen=True)
class MinimapCalibration:
    success: bool
    scale: float
    mode: str
    confidence: float
    map_x: float
    map_y: float
    heading_deg: float | None = None


@dataclass(frozen=True)
class MinimapTrackResult:
    valid: bool
    map_x: float
    map_y: float
    heading_deg: float | None
    confidence: float
    used_scale: float


@lru_cache(maxsize=64)
def build_annular_mask(
    size: int, inner_ratio: float = 0.22, outer_ratio: float = 0.78
) -> np.ndarray:
    """Create a uint8 circular ring mask (0/255) excluding compass rim and central player icon."""
    yy, xx = np.ogrid[:size, :size]
    c = (size - 1) * 0.5
    r = size * 0.5
    dist2 = (xx - c) ** 2 + (yy - c) ** 2
    mask = (dist2 >= (r * inner_ratio) ** 2) & (dist2 <= (r * outer_ratio) ** 2)
    return (mask.astype(np.uint8) * 255)


def extract_center_heading(
    minimap_bgr: np.ndarray,
    map_ref_bgr: np.ndarray | None = None,
) -> float | None:
    """Estimate player compass heading (0=N, 90=E, 180=S, 270=W) from the center view cone & chevron."""
    if minimap_bgr is None or minimap_bgr.size == 0:
        return None
    h, w = minimap_bgr.shape[:2]
    if h < 40 or w < 40:
        return None

    cx, cy = (w - 1) * 0.5, (h - 1) * 0.5
    radius = min(h, w) * 0.5
    yy, xx = np.mgrid[:h, :w].astype(np.float32)
    dx = xx - cx
    dy = yy - cy
    dist = np.hypot(dx, dy)

    # View cone extends cleanly outward from the center player chevron in [0.08R .. 0.36R].
    cone_band = (dist >= radius * 0.08) & (dist <= radius * 0.36)
    hsv = cv2.cvtColor(minimap_bgr, cv2.COLOR_BGR2HSV)
    v_f = hsv[:, :, 2].astype(np.float32)
    s_f = hsv[:, :, 1].astype(np.float32)
    h_f = hsv[:, :, 0].astype(np.float32)

    if map_ref_bgr is not None and map_ref_bgr.shape == minimap_bgr.shape:
        ref_v = cv2.cvtColor(map_ref_bgr, cv2.COLOR_BGR2HSV)[:, :, 2].astype(np.float32)
        weights = np.maximum(0.0, v_f - ref_v - 10.0)
    else:
        band_v = v_f[cone_band]
        if band_v.size < 32 or float(np.std(band_v)) < 5.0:
            return None
        thresh = float(np.percentile(band_v, 68))
        bright_excess = np.maximum(0.0, v_f - thresh)
        warm_boost = np.where((h_f >= 14) & (h_f <= 38) & (s_f >= 25), 1.6, 1.0).astype(np.float32)
        weights = bright_excess * warm_boost

    weights = np.where(cone_band, weights, 0.0)
    if float(weights.sum()) < 50.0:
        return None

    # Compass angle: 0=North (0,-1), 90=East (1,0), 180=South (0,1), 270=West (-1,0).
    angles_deg = (np.degrees(np.arctan2(dx, -dy)) + 360.0) % 360.0
    n_bins = 72  # 5 deg per bin
    hist, _ = np.histogram(angles_deg, bins=n_bins, range=(0.0, 360.0), weights=weights)

    kernel = np.array([1, 2, 3, 4, 5, 6, 5, 4, 3, 2, 1], dtype=np.float64)
    padded = np.concatenate([hist[-5:], hist, hist[:5]])
    smoothed = np.convolve(padded, kernel, mode="valid")
    peak_bin = int(np.argmax(smoothed))
    if float(smoothed[peak_bin]) <= 0.0:
        return None
    return float((peak_bin * (360.0 / n_bins) + 2.5) % 360.0)


def _rotate_image(img: np.ndarray, angle_deg: float) -> np.ndarray:
    h, w = img.shape[:2]
    M = cv2.getRotationMatrix2D((w * 0.5, h * 0.5), angle_deg, 1.0)
    return cv2.warpAffine(img, M, (w, h), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)


def _build_clean_minimap_mask(tpl_bgr: np.ndarray | None, side: int) -> np.ndarray:
    """Exclude floating bright white/cyan/red UI icons from the annular terrain ring mask."""
    mask = build_annular_mask(side)
    if tpl_bgr is None or tpl_bgr.shape[0] != side or tpl_bgr.shape[1] != side:
        return mask
    hsv = cv2.cvtColor(tpl_bgr, cv2.COLOR_BGR2HSV)
    h = hsv[:, :, 0]
    s = hsv[:, :, 1]
    v = hsv[:, :, 2]
    ui_icon = (
        ((v >= 205) & (s <= 65))
        | ((h >= 85) & (h <= 115) & (s >= 90) & (v >= 140))
        | (((h <= 8) | (h >= 168)) & (s >= 120) & (v >= 140))
    )
    if not np.any(ui_icon):
        return mask
    ui_u8 = cv2.dilate(ui_icon.astype(np.uint8) * 255, np.ones((3, 3), np.uint8))
    cand = cv2.bitwise_and(mask, cv2.bitwise_not(ui_u8))
    if int(cand.sum()) >= int(mask.sum() * 0.40):
        return cand
    return mask


def _match_masked_patch(
    search_gray: np.ndarray,
    search_edges: np.ndarray,
    mini_gray: np.ndarray,
    mini_edges: np.ndarray,
    scale: float,
    angle_deg: float = 0.0,
    mini_bgr: np.ndarray | None = None,
) -> tuple[float, float, float]:
    """Match resized/masked minimap onto search crop. Returns (score, rel_cx, rel_cy)."""
    mh, mw = mini_gray.shape[:2]
    full_side = max(24, int(round(min(mh, mw) * scale)))
    sh, sw = search_gray.shape[:2]
    if full_side >= sh or full_side >= sw:
        return (-1.0, 0.0, 0.0)

    # Downsample large templates/windows by 0.5x to keep per-frame matchTemplate under ~5 ms.
    ds = 0.5 if full_side > 130 else 1.0
    side = max(24, int(round(full_side * ds)))
    if ds < 1.0:
        s_w = max(side + 2, int(round(sw * ds)))
        s_h = max(side + 2, int(round(sh * ds)))
        sg = cv2.resize(search_gray, (s_w, s_h), interpolation=cv2.INTER_AREA)
        se = cv2.resize(search_edges, (s_w, s_h), interpolation=cv2.INTER_AREA)
    else:
        sg, se = search_gray, search_edges

    if side >= sg.shape[0] or side >= sg.shape[1]:
        return (-1.0, 0.0, 0.0)

    interp = cv2.INTER_AREA if side < min(mh, mw) else cv2.INTER_LINEAR
    tpl_g = cv2.resize(mini_gray, (side, side), interpolation=interp)
    tpl_e = cv2.resize(mini_edges, (side, side), interpolation=interp)
    tpl_bgr = cv2.resize(mini_bgr, (side, side), interpolation=interp) if mini_bgr is not None else None
    if abs(angle_deg) > 0.5:
        tpl_g = _rotate_image(tpl_g, angle_deg)
        tpl_e = _rotate_image(tpl_e, angle_deg)
        if tpl_bgr is not None:
            tpl_bgr = _rotate_image(tpl_bgr, angle_deg)

    mask = _build_clean_minimap_mask(tpl_bgr, side)
    ring_vals = tpl_g[mask > 0]
    if ring_vals.size < 32 or float(np.std(ring_vals)) < 6.0:
        return (0.0, 0.0, 0.0)

    res_g = cv2.matchTemplate(sg, tpl_g, cv2.TM_CCOEFF_NORMED, mask=mask)
    res_e = cv2.matchTemplate(se, tpl_e, cv2.TM_CCOEFF_NORMED, mask=mask)
    res_g = np.nan_to_num(res_g, nan=-1.0, posinf=-1.0, neginf=-1.0)
    res_e = np.nan_to_num(res_e, nan=-1.0, posinf=-1.0, neginf=-1.0)

    blended = 0.72 * res_g + 0.28 * res_e
    _, max_val, _, max_loc = cv2.minMaxLoc(blended)
    if not math.isfinite(max_val):
        return (0.0, 0.0, 0.0)

    inv_ds = 1.0 / ds
    rel_cx = (float(max_loc[0]) + side * 0.5) * inv_ds
    rel_cy = (float(max_loc[1]) + side * 0.5) * inv_ds
    return (float(max_val), rel_cx, rel_cy)


class MinimapTracker:
    """Auto-calibrating local minimap tracker operating on map.webp grayscale + edge patches."""

    def __init__(self, assets: MapAssets, confidence_threshold: float = 0.42) -> None:
        self._assets = assets
        self._conf_thresh = confidence_threshold

    def update_assets(self, assets: MapAssets) -> None:
        """Atomically swap MapAssets reference for hot-reloaded map.webp."""
        self._assets = assets

    def _crop_search(self, cx: float, cy: float, half_size: int) -> tuple[np.ndarray, np.ndarray, int, int]:
        assets = self._assets
        x0 = max(0, int(round(cx)) - half_size)
        y0 = max(0, int(round(cy)) - half_size)
        x1 = min(MAP_WIDTH, int(round(cx)) + half_size)
        y1 = min(MAP_HEIGHT, int(round(cy)) + half_size)
        return (
            assets.gray[y0:y1, x0:x1],
            assets.edges[y0:y1, x0:x1],
            x0,
            y0,
        )

    def calibrate(
        self,
        minimap_bgr: np.ndarray,
        anchor_x: float,
        anchor_y: float,
        mode: str = "north_up",
        hint_heading: float = 0.0,
    ) -> MinimapCalibration:
        fail = MinimapCalibration(False, 1.0, mode, 0.0, anchor_x, anchor_y, None)
        if minimap_bgr is None or minimap_bgr.size == 0:
            return fail

        mini_gray = cv2.cvtColor(minimap_bgr, cv2.COLOR_BGR2GRAY)
        # A uniform loading screen cannot provide any map features. Avoid
        # dozens of resize/match operations on each black frame.
        low, high, _, _ = cv2.minMaxLoc(mini_gray)
        if high - low < 6.0:
            return fail
        mini_edges = compute_edge_map(mini_gray)
        search_g, search_e, ox, oy = self._crop_search(anchor_x, anchor_y, half_size=450)
        if search_g.shape[0] < 100 or search_g.shape[1] < 100:
            return fail

        # De-rotation angle: facing East (90 deg) puts North left (+90 CCW), so rotate -90 CW to restore North-up.
        derot_angle = -float(hint_heading) if mode == "rotating" else 0.0

        best_score = -1.0
        best_scale = 1.0
        best_xy = (anchor_x, anchor_y)
        # Cover the full supported interval; the old coarse maximum
        # 2.75 meant the fine search never reached 3.20.
        for s in np.arange(0.45, 3.21, 0.10):
            score, rcx, rcy = _match_masked_patch(
                search_g, search_e, mini_gray, mini_edges, float(s), derot_angle, mini_bgr=minimap_bgr
            )
            if score > best_score:
                best_score = score
                best_scale = float(s)
                best_xy = (ox + rcx, oy + rcy)

        lo = max(0.45, best_scale - 0.12)
        hi = min(3.20, best_scale + 0.12)
        for s in np.arange(lo, hi + 1e-6, 0.02):
            score, rcx, rcy = _match_masked_patch(
                search_g, search_e, mini_gray, mini_edges, float(s), derot_angle, mini_bgr=minimap_bgr
            )
            if score > best_score:
                best_score = score
                best_scale = float(s)
                best_xy = (ox + rcx, oy + rcy)

        success = best_score >= self._conf_thresh
        heading: float | None = None
        if success:
            if mode == "north_up":
                ref_patch = self._extract_aligned_ref(best_xy[0], best_xy[1], best_scale, minimap_bgr.shape[:2])
                heading = extract_center_heading(minimap_bgr, map_ref_bgr=ref_patch)
            else:
                heading = float(hint_heading % 360.0)

        return MinimapCalibration(
            success=success,
            scale=best_scale,
            mode=mode,
            confidence=max(0.0, best_score),
            map_x=best_xy[0],
            map_y=best_xy[1],
            heading_deg=heading,
        )

    def track(
        self,
        minimap_bgr: np.ndarray,
        prev_x: float,
        prev_y: float,
        scale: float,
        mode: str = "north_up",
        prev_heading: float | None = None,
        search_radius: int = 160,
    ) -> MinimapTrackResult:
        if minimap_bgr is None or minimap_bgr.size == 0:
            return MinimapTrackResult(False, prev_x, prev_y, prev_heading, 0.0, scale)

        mini_gray = cv2.cvtColor(minimap_bgr, cv2.COLOR_BGR2GRAY)
        mini_edges = compute_edge_map(mini_gray)
        # A fixed 320px window cannot even contain large zoomed-out
        # minimap templates. Keep the existing window for usual small
        # patches; grow only enough for template + bounded local movement.
        if not math.isfinite(scale) or scale <= 0:
            return MinimapTrackResult(False, prev_x, prev_y, prev_heading, 0.0, scale)
        template_half = min(minimap_bgr.shape[:2]) * scale * 0.54
        search_radius = min(480, max(int(search_radius), math.ceil(template_half + 40)))
        search_g, search_e, ox, oy = self._crop_search(prev_x, prev_y, half_size=search_radius)
        if search_g.shape[0] < 60 or search_g.shape[1] < 60:
            return MinimapTrackResult(False, prev_x, prev_y, prev_heading, 0.0, scale)

        angles = [0.0]
        if mode == "rotating":
            base_a = prev_heading or 0.0
            angles = [base_a + da for da in (-24.0, -12.0, 0.0, 12.0, 24.0)]

        best_score = -1.0
        best_xy = (prev_x, prev_y)
        best_scale = scale
        best_angle = angles[0]

        for ang in angles:
            derot = -ang if mode == "rotating" else 0.0
            score, rcx, rcy = _match_masked_patch(
                search_g, search_e, mini_gray, mini_edges, scale, derot, mini_bgr=minimap_bgr
            )
            if score > best_score:
                best_score = score
                best_xy = (ox + rcx, oy + rcy)
                best_scale = scale
                best_angle = ang

        # Multi-scale fallback for mount/Pegasus/sprint minimap zoom drift.
        if best_score < 0.62:
            derot = -best_angle if mode == "rotating" else 0.0
            for mult in (0.92, 1.08):
                cand_scale = scale * mult
                score, rcx, rcy = _match_masked_patch(
                    search_g, search_e, mini_gray, mini_edges, cand_scale, derot, mini_bgr=minimap_bgr
                )
                if score > best_score:
                    best_score = score
                    best_xy = (ox + rcx, oy + rcy)
                    best_scale = cand_scale
            if best_score < 0.48:
                for mult in (0.80, 1.20, 1.35):
                    cand_scale = scale * mult
                    score, rcx, rcy = _match_masked_patch(
                        search_g, search_e, mini_gray, mini_edges, cand_scale, derot, mini_bgr=minimap_bgr
                    )
                    if score > best_score:
                        best_score = score
                        best_xy = (ox + rcx, oy + rcy)
                        best_scale = cand_scale

        valid = best_score >= self._conf_thresh
        heading: float | None = prev_heading
        if valid:
            if mode == "north_up":
                ref_patch = self._extract_aligned_ref(best_xy[0], best_xy[1], best_scale, minimap_bgr.shape[:2])
                heading = extract_center_heading(minimap_bgr, map_ref_bgr=ref_patch)
            else:
                heading = best_angle % 360.0
        return MinimapTrackResult(
            valid=valid,
            map_x=best_xy[0] if valid else prev_x,
            map_y=best_xy[1] if valid else prev_y,
            heading_deg=heading,
            confidence=max(0.0, best_score),
            used_scale=best_scale,
        )

    def _extract_aligned_ref(
        self, map_x: float, map_y: float, scale: float, target_hw: tuple[int, int]
    ) -> np.ndarray | None:
        th, tw = target_hw
        half_w = int(round(tw * scale * 0.5))
        half_h = int(round(th * scale * 0.5))
        x0 = int(round(map_x)) - half_w
        y0 = int(round(map_y)) - half_h
        x1 = x0 + half_w * 2
        y1 = y0 + half_h * 2
        if x0 < 0 or y0 < 0 or x1 > MAP_WIDTH or y1 > MAP_HEIGHT or x1 <= x0 or y1 <= y0:
            return None
        crop = self._assets.bgr[y0:y1, x0:x1]
        return cv2.resize(crop, (tw, th), interpolation=cv2.INTER_AREA)
