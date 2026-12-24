from __future__ import annotations

import math
import threading
from dataclasses import dataclass

import cv2
import numpy as np

from tracker.map_assets import MAP_HEIGHT, MAP_WIDTH, MapAssets

_CANONICAL_H = 570.0


@dataclass(frozen=True)
class BigMapMatch:
    matched: bool
    map_x: float
    map_y: float
    scale: float
    inliers: int
    player_icon_found: bool
    player_screen_xy: tuple[float, float] | None
    bigmap_visible: bool = False


def detect_golden_player_icon(
    bigmap_bgr: np.ndarray,
    map_ref_bgr: np.ndarray | None = None,
) -> tuple[float, float] | None:
    """Detect the Victorian warm-gold V-chevron player badge on the in-game big map.

    Normalizes input to canonical ~570p height for resolution invariance across 720p..4K,
    masks out base-map artwork via `map_ref_bgr` diffing, and requires a compact dark
    square badge surrounding the bright gold chevron on >= 3 sides.
    """
    orig_h, orig_w = bigmap_bgr.shape[:2]
    if orig_h < 120 or orig_w < 160:
        return None

    # Normalize to canonical height so thresholds behave identically across 720p/1080p/1440p/4K.
    norm_ratio = min(1.0, _CANONICAL_H / float(orig_h))
    if norm_ratio < 0.99:
        w = max(160, int(round(orig_w * norm_ratio)))
        h = max(120, int(round(orig_h * norm_ratio)))
        work_bgr = cv2.resize(bigmap_bgr, (w, h), interpolation=cv2.INTER_AREA)
        work_ref = (
            cv2.resize(map_ref_bgr, (w, h), interpolation=cv2.INTER_AREA)
            if (map_ref_bgr is not None and map_ref_bgr.shape == bigmap_bgr.shape)
            else None
        )
    else:
        w, h = orig_w, orig_h
        work_bgr = bigmap_bgr
        work_ref = (
            map_ref_bgr
            if (map_ref_bgr is not None and map_ref_bgr.shape == bigmap_bgr.shape)
            else None
        )

    # Ignore outer HUD borders (top-left progress, top-right icons, right zoom slider, bottom-left UID).
    x0, x1 = int(w * 0.10), int(w * 0.88)
    y0, y1 = int(h * 0.12), int(h * 0.88)
    roi = work_bgr[y0:y1, x0:x1]
    hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)

    # Warm gold chevron: H in [18..31], moderate-high saturation, bright V.
    gold_mask = (
        (hsv[:, :, 0] >= 18)
        & (hsv[:, :, 0] <= 31)
        & (hsv[:, :, 1] >= 60)
        & (hsv[:, :, 1] <= 185)
        & (hsv[:, :, 2] >= 150)
    )

    max_diff: np.ndarray | None = None
    if work_ref is not None:
        ref_roi = work_ref[y0:y1, x0:x1]
        max_diff = np.max(cv2.absdiff(roi, ref_roi), axis=2)
        gold_mask = gold_mask & (max_diff >= 40)

    mask_u8 = gold_mask.astype(np.uint8)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
    closed = cv2.morphologyEx(mask_u8, cv2.MORPH_CLOSE, kernel)

    num_labels, _, stats, centroids = cv2.connectedComponentsWithStats(closed, connectivity=8)
    scale_ref = min(w, h) / _CANONICAL_H
    min_dim = max(6, int(round(7 * scale_ref)))
    max_dim = max(20, int(round(24 * scale_ref)))
    min_area = max(20, int(round(24 * scale_ref * scale_ref)))
    max_area = max(180, int(round(320 * scale_ref * scale_ref)))
    pad = max(5, int(round(8 * scale_ref)))
    wide_pad = max(14, int(round(22 * scale_ref)))

    v_chan = hsv[:, :, 2]
    best_score = -1.0
    best_xy: tuple[float, float] | None = None

    for idx in range(1, num_labels):
        bx = int(stats[idx, cv2.CC_STAT_LEFT])
        by = int(stats[idx, cv2.CC_STAT_TOP])
        bw = int(stats[idx, cv2.CC_STAT_WIDTH])
        bh = int(stats[idx, cv2.CC_STAT_HEIGHT])
        area = int(stats[idx, cv2.CC_STAT_AREA])

        if not (min_dim <= bw <= max_dim and min_dim <= bh <= max_dim):
            continue
        if not (min_area <= area <= max_area):
            continue
        aspect = max(bw, bh) / max(1, min(bw, bh))
        if aspect > 2.0:
            continue

        # Reject district name banners: gold/ivory text characters sit horizontally beside
        # neighboring bright UI text pixels inside a wide horizontal strip.
        wy0 = max(0, by - 4)
        wy1 = min(roi.shape[0], by + bh + 4)
        wx0 = max(0, bx - wide_pad)
        wx1 = min(roi.shape[1], bx + bw + wide_pad)
        neighbor_gold = int(closed[wy0:wy1, wx0:wx1].sum()) - area
        if neighbor_gold > max(10, int(area * 0.45)):
            continue

        if max_diff is not None:
            # Count bright UI overlay pixels (neighboring Chinese/English text letters)
            # horizontally flanking this component outside a small 3px margin.
            ui_bright = (v_chan[wy0:wy1, wx0:wx1] >= 140) & (max_diff[wy0:wy1, wx0:wx1] >= 35)
            ui_bright = ui_bright.copy()
            lx0 = max(0, (bx - 3) - wx0)
            lx1 = min(ui_bright.shape[1], (bx + bw + 3) - wx0)
            ui_bright[:, lx0:lx1] = False
            if int(ui_bright.sum()) >= max(16, int(area * 0.55)):
                continue

        comp_mask = closed[by : by + bh, bx : bx + bw] > 0
        mean_gold_v = float(np.mean(v_chan[by : by + bh, bx : bx + bw][comp_mask]))
        if mean_gold_v < 162.0:
            continue

        mean_diff_score = 0.0
        if max_diff is not None:
            mean_diff_val = float(np.mean(max_diff[by : by + bh, bx : bx + bw][comp_mask]))
            if mean_diff_val < 45.0:
                continue
            mean_diff_score = mean_diff_val / 255.0

        # Player chevron sits inside a compact dark square badge surrounding it on >= 3 sides.
        sy0 = max(0, by - pad)
        sy1 = min(roi.shape[0], by + bh + pad)
        sx0 = max(0, bx - pad)
        sx1 = min(roi.shape[1], bx + bw + pad)
        top_strip = v_chan[sy0:by, sx0:sx1]
        bot_strip = v_chan[by + bh : sy1, sx0:sx1]
        left_strip = v_chan[sy0:sy1, sx0:bx]
        right_strip = v_chan[sy0:sy1, bx + bw : sx1]
        side_ratios = [
            float(np.mean(strip < 110))
            for strip in (top_strip, bot_strip, left_strip, right_strip)
            if strip.size >= 4
        ]
        if len(side_ratios) < 4:
            continue
        dark_sides = sum(1 for r in side_ratios if r >= 0.25)
        overall_dark = float(np.mean(side_ratios))
        # Newer map UI builds render the player chevron as an open cream arrow
        # without a fully enclosed dark badge.  With a warped reference image
        # available, the diff gate already rejects static map artwork, so allow
        # the two-sided shadow variant while keeping the stricter legacy rule
        # for standalone colour-only detection.
        min_dark_sides = 2 if max_diff is not None else 3
        min_overall_dark = 0.25 if max_diff is not None else 0.35
        if dark_sides < min_dark_sides or overall_dark < min_overall_dark:
            continue

        cx_norm = float(centroids[idx][0]) + x0
        cy_norm = float(centroids[idx][1]) + y0
        center_dist = math.hypot((cx_norm - w * 0.5) / w, (cy_norm - h * 0.5) / h)
        size_score = min(1.0, area / max(1.0, 42.0 * scale_ref * scale_ref))
        score = (
            (mean_gold_v / 255.0) * 1.5
            + size_score * 1.0
            + min(side_ratios) * 1.2
            + mean_diff_score * 0.8
            - 0.35 * center_dist
        )
        if score > best_score:
            best_score = score
            best_xy = (cx_norm / (w / float(orig_w)), cy_norm / (h / float(orig_h)))

    return best_xy


class BigMapMatcher:
    """Matches an in-game big-map screenshot onto map.webp via SIFT + RANSAC similarity transform."""

    def __init__(self, assets: MapAssets) -> None:
        self._lock = threading.Lock()
        self._assets = assets
        self._sift = cv2.SIFT_create(nfeatures=1200)
        self._flann = self._build_flann(assets)

    @staticmethod
    def _build_flann(assets: MapAssets) -> cv2.FlannBasedMatcher:
        index_params = dict(algorithm=1, trees=4)  # FLANN_INDEX_KDTREE
        search_params = dict(checks=32)
        flann = cv2.FlannBasedMatcher(index_params, search_params)
        flann.add([assets.descriptors.astype(np.float32)])
        flann.train()
        return flann

    def update_assets(self, assets: MapAssets) -> None:
        """Thread-safely swap underlying MapAssets and pre-trained FLANN index."""
        new_flann = self._build_flann(assets)
        with self._lock:
            self._assets = assets
            self._flann = new_flann

    def match_frame(
        self, frame_bgr: np.ndarray, allow_center_fallback: bool = True
    ) -> BigMapMatch:
        no_match = BigMapMatch(
            matched=False,
            map_x=0.0,
            map_y=0.0,
            scale=1.0,
            inliers=0,
            player_icon_found=False,
            player_screen_xy=None,
            bigmap_visible=False,
        )
        if frame_bgr is None or frame_bgr.size == 0:
            return no_match

        fh, fw = frame_bgr.shape[:2]
        if fh < 120 or fw < 160:
            return no_match

        # Sample central 72% x 72% to avoid outer HUD chrome.
        x0, x1 = int(fw * 0.14), int(fw * 0.86)
        y0, y1 = int(fh * 0.14), int(fh * 0.86)
        crop = frame_bgr[y0:y1, x0:x1]
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)

        max_w = 640
        resize_ratio = 1.0
        if gray.shape[1] > max_w:
            resize_ratio = max_w / float(gray.shape[1])
            gray = cv2.resize(
                gray,
                (max_w, max(64, int(round(gray.shape[0] * resize_ratio)))),
                interpolation=cv2.INTER_AREA,
            )

        kps, des = self._sift.detectAndCompute(gray, None)
        if not kps or des is None or len(kps) < 20:
            return no_match

        with self._lock:
            assets = self._assets
            flann = self._flann
            matches = flann.knnMatch(des.astype(np.float32), k=2)
        good = [
            m
            for pair in matches
            if len(pair) == 2
            for m, n in [pair]
            if m.distance < 0.72 * n.distance
        ]
        if len(good) < 20:
            return no_match

        src_pts = np.float32(
            [
                [
                    kps[m.queryIdx].pt[0] / resize_ratio + x0,
                    kps[m.queryIdx].pt[1] / resize_ratio + y0,
                ]
                for m in good
            ]
        ).reshape(-1, 1, 2)
        dst_pts = np.float32([assets.kp_pts[m.trainIdx] for m in good]).reshape(-1, 1, 2)

        M, inlier_mask = cv2.estimateAffinePartial2D(
            src_pts,
            dst_pts,
            method=cv2.RANSAC,
            ransacReprojThreshold=6.0,
            maxIters=2000,
            confidence=0.995,
        )
        if M is None or inlier_mask is None:
            return no_match

        inliers = int(inlier_mask.sum())
        if inliers < 20:
            return no_match

        # Validate near-zero rotation and sensible scale (big map is always north-up).
        scale = math.hypot(float(M[0, 0]), float(M[1, 0]))
        rot_deg = abs(math.degrees(math.atan2(float(M[1, 0]), float(M[0, 0]))))
        if not (0.15 <= scale <= 6.0) or rot_deg > 5.0:
            return no_match

        # Warp map.webp directly at canonical ~570p height instead of full 4K to save CPU & RAM.
        norm_ratio = min(1.0, _CANONICAL_H / float(fh))
        if norm_ratio < 0.99:
            nw = max(160, int(round(fw * norm_ratio)))
            nh = max(120, int(round(fh * norm_ratio)))
            sx_r = nw / float(fw)
            sy_r = nh / float(fh)
            frame_small = cv2.resize(frame_bgr, (nw, nh), interpolation=cv2.INTER_AREA)
            M_small = M.copy()
            M_small[:, 0] /= sx_r
            M_small[:, 1] /= sy_r
            M_inv_small = cv2.invertAffineTransform(M_small)
            warped_ref = cv2.warpAffine(
                assets.bgr,
                M_inv_small,
                (nw, nh),
                flags=cv2.INTER_LINEAR,
                borderMode=cv2.BORDER_REPLICATE,
            )
            icon_small = detect_golden_player_icon(frame_small, map_ref_bgr=warped_ref)
            icon_xy = (icon_small[0] / sx_r, icon_small[1] / sy_r) if icon_small is not None else None
        else:
            M_inv = cv2.invertAffineTransform(M)
            warped_ref = cv2.warpAffine(
                assets.bgr, M_inv, (fw, fh), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE
            )
            icon_xy = detect_golden_player_icon(frame_bgr, map_ref_bgr=warped_ref)
        if icon_xy is not None:
            sx, sy = icon_xy
            player_icon_found = True
        elif allow_center_fallback:
            sx, sy = fw * 0.5, fh * 0.5
            player_icon_found = False
        else:
            return BigMapMatch(
                matched=False,
                map_x=0.0,
                map_y=0.0,
                scale=scale,
                inliers=inliers,
                player_icon_found=False,
                player_screen_xy=None,
                bigmap_visible=True,
            )

        mx = float(M[0, 0] * sx + M[0, 1] * sy + M[0, 2])
        my = float(M[1, 0] * sx + M[1, 1] * sy + M[1, 2])
        if not (0.0 <= mx <= MAP_WIDTH and 0.0 <= my <= MAP_HEIGHT):
            return BigMapMatch(
                matched=False,
                map_x=0.0,
                map_y=0.0,
                scale=scale,
                inliers=inliers,
                player_icon_found=False,
                player_screen_xy=None,
                bigmap_visible=True,
            )

        return BigMapMatch(
            matched=True,
            map_x=mx,
            map_y=my,
            scale=scale,
            inliers=inliers,
            player_icon_found=player_icon_found,
            player_screen_xy=icon_xy,
            bigmap_visible=True,
        )
