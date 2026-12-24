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


@lru_cache(maxsize=32)
def _heading_geometry(height: int, width: int) -> tuple[np.ndarray, np.ndarray]:
    """缓存视野锥朝向提取所需的极坐标掩码与罗盘角度数组。

    每帧跟踪都会计算朝向，缓存按尺寸复用的几何数组可避免 256px 及以上
    小地图裁剪帧重复分配内存与三角函数开销。
    """
    cx, cy = (width - 1) * 0.5, (height - 1) * 0.5
    yy, xx = np.mgrid[:height, :width].astype(np.float32)
    dx = xx - cx
    dy = yy - cy
    dist = np.hypot(dx, dy)
    radius = min(height, width) * 0.5
    # 视野锥在中心角色箭头外侧 [0.12R .. 0.40R] 扇区内最为明显
    cone_band = (dist >= radius * 0.12) & (dist <= radius * 0.40)
    angles_deg = (np.degrees(np.arctan2(dx, -dy)) + 360.0) % 360.0
    return cone_band, angles_deg


def _score_chevron_component(
    comp_mask: np.ndarray,
    full_mask: np.ndarray,
    val_roi: np.ndarray,
    cx: float,
    cy: float,
    radius: float,
    full_area: int,
    ref_diff_roi: np.ndarray | None = None,
    require_dark_border: bool = False,
) -> tuple[float, float] | None:
    """对候选中心箭头连通域做几何拟合与打分，返回 (质量分, 罗盘朝向角) 或 None。

    角色箭头绕外接圆心附近旋转，前尖与两侧翼尖到小地图圆心的距离几乎相等，
    因此不能按“距圆心最远像素”找尖端；改为用最小外接三角形 + 凹口质心偏移 +
    底边镂空检测 + 等腰对称性共同判定真正的前尖顶点，对 ROI 圆心偏移完全鲁棒。
    """
    ys, xs = np.where(comp_mask > 0)
    area = int(ys.size)
    if area < 12:
        return None

    mcx = float(xs.mean())
    mcy = float(ys.mean())
    center_dist = math.hypot(mcx - cx, mcy - cy)
    if center_dist > radius * 0.24:
        return None

    cnts, _ = cv2.findContours(comp_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    if not cnts:
        return None
    cnt = max(cnts, key=cv2.contourArea)
    cnt_area = float(cv2.contourArea(cnt))
    if cnt_area < 10.0:
        return None

    hull = cv2.convexHull(cnt)
    hull_area = float(cv2.contourArea(hull))
    if hull_area < 12.0:
        return None
    solidity = cnt_area / hull_area

    # 用最小外接三角形贴合箭头的三个主顶点（前尖 + 左右两翼尖）
    tri_area, tri = cv2.minEnclosingTriangle(cnt.astype(np.float32))
    if tri is None or tri_area < 12.0:
        return None
    tri_pts = tri.reshape(3, 2).astype(np.float64)
    fill_vs_tri = cnt_area / float(tri_area)
    if fill_vs_tri < 0.22 or fill_vs_tri > 0.96:
        return None
    hull_vs_tri = hull_area / float(tri_area)
    if hull_vs_tri < 0.62:
        return None

    # 凸包质心指向实体质心的向量必然指向前尖（因尾部 V 形缺口挖掉了后侧面积）
    hm = cv2.moments(hull)
    if abs(hm["m00"]) < 1e-6:
        return None
    hcx = hm["m10"] / hm["m00"]
    hcy = hm["m01"] / hm["m00"]
    shift_vec = np.array([mcx - hcx, mcy - hcy], dtype=np.float64)
    shift_norm = float(np.linalg.norm(shift_vec))

    # 角色箭头外围带有深棕色描边，校验外圈明度差可过滤普通亮色地形误检
    k3 = np.ones((3, 3), np.uint8)
    outer_k = np.ones((5, 5), np.uint8) if radius < 90.0 else np.ones((7, 7), np.uint8)
    border_ring = cv2.dilate(comp_mask, outer_k) - cv2.dilate(comp_mask, k3)
    border_vals = val_roi[border_ring > 0]
    fill_vals = val_roi[comp_mask > 0]
    if border_vals.size == 0 or fill_vals.size == 0:
        return None
    fill_med = float(np.median(fill_vals))
    border_med = float(np.median(border_vals))
    border_contrast = (fill_med - border_med) / 255.0
    if require_dark_border and border_contrast < 0.14:
        return None

    # 若提供对齐底图参考，验证候选区域确实是前景叠加层而非静态亮色屋顶/道路
    ref_fg_ratio = 1.0
    if ref_diff_roi is not None:
        comp_diffs = ref_diff_roi[comp_mask > 0]
        ref_fg_ratio = float(np.mean(comp_diffs >= 20))
        if ref_fg_ratio < 0.35:
            return None

    roi_h, roi_w = comp_mask.shape[:2]
    edges = [
        float(np.linalg.norm(tri_pts[1] - tri_pts[2])),  # 顶点 0 的对边
        float(np.linalg.norm(tri_pts[0] - tri_pts[2])),  # 顶点 1 的对边
        float(np.linalg.norm(tri_pts[0] - tri_pts[1])),  # 顶点 2 的对边
    ]
    best_v_score = -1e9
    best_v_idx = -1
    best_u = np.array([0.0, -1.0], dtype=np.float64)
    best_tail_bonus = 0.0
    vertex_scores: list[float] = []

    for i in range(3):
        v_tip = tri_pts[i]
        v_a = tri_pts[(i + 1) % 3]
        v_b = tri_pts[(i + 2) % 3]
        mid_base = 0.5 * (v_a + v_b)
        vec = v_tip - mid_base
        vlen = float(np.linalg.norm(vec))
        if vlen < 3.0:
            vertex_scores.append(-1e9)
            continue
        u = vec / vlen

        # 1. 等腰对称性：真前尖相邻两条侧边长度应几乎相等
        side1 = edges[(i + 1) % 3]
        side2 = edges[(i + 2) % 3]
        base = edges[i]
        iso_sym = 1.0 - abs(side1 - side2) / max(1e-6, max(side1, side2))

        # 2. 凹口质心偏移一致性：真前尖与 (凸包质心 -> 掩码质心) 同向
        if shift_norm > 0.35:
            shift_align = float(np.dot(shift_vec / shift_norm, u))
            shift_strength = min(1.0, shift_norm / max(1.5, vlen * 0.08))
            notch_shift_score = shift_align * shift_strength
        else:
            notch_shift_score = 0.0

        # 3. 对边凹口镂空度：真前尖对边为尾部 V 形缺口（多为背景），两翼对边为实心侧棱
        ts = np.linspace(0.22, 0.78, 9)
        empties: list[float] = []
        for t in ts:
            pt = (1.0 - t) * v_a + t * v_b + u * (vlen * 0.08)
            px_i = int(round(pt[0]))
            py_i = int(round(pt[1]))
            if 0 <= px_i < roi_w and 0 <= py_i < roi_h:
                empties.append(0.0 if comp_mask[py_i, px_i] > 0 else 1.0)
        base_empty = float(np.mean(empties)) if empties else 0.0

        # 4. 锐角特征加分：纸飞机箭头前尖通常比尾翼更尖（底边略短于侧边）
        avg_side = 0.5 * (side1 + side2)
        sharp_bonus = float(np.clip((avg_side - base) / max(1.0, avg_side), -0.3, 0.4))

        # 5. 双层内尾加分：白银之城角色图标在 V 形凹口内藏有一枚同向小尾标
        tail_pt = mid_base + u * (vlen * 0.14)
        tx_i, ty_i = int(round(tail_pt[0])), int(round(tail_pt[1]))
        tail_bonus = 0.0
        if 2 <= tx_i < roi_w - 2 and 2 <= ty_i < roi_h - 2:
            patch_other = (full_mask[ty_i - 2 : ty_i + 3, tx_i - 2 : tx_i + 3] > 0) & (
                comp_mask[ty_i - 2 : ty_i + 3, tx_i - 2 : tx_i + 3] == 0
            )
            if np.any(patch_other):
                tail_bonus = 0.6

        v_score = (
            2.2 * notch_shift_score
            + 2.0 * base_empty
            + 1.6 * iso_sym
            + 0.8 * sharp_bonus
            + tail_bonus
        )
        vertex_scores.append(v_score)
        if v_score > best_v_score:
            best_v_score = v_score
            best_v_idx = i
            best_u = u
            best_tail_bonus = tail_bonus

    if best_v_idx < 0:
        return None

    # 要求胜出顶点与次优顶点有清晰分差，且满足基本等腰比例，避免圆斑/杂块误判
    sorted_vs = sorted(vertex_scores, reverse=True)
    margin = sorted_vs[0] - sorted_vs[1]
    if margin < 0.70:
        return None
    w_side1 = edges[(best_v_idx + 1) % 3]
    w_side2 = edges[(best_v_idx + 2) % 3]
    w_iso = 1.0 - abs(w_side1 - w_side2) / max(1e-6, max(w_side1, w_side2))
    if w_iso < 0.65:
        return None

    heading = float((math.degrees(math.atan2(best_u[0], -best_u[1])) + 360.0) % 360.0)

    center_score = 1.0 - center_dist / max(1.0, radius * 0.24)
    size_score = min(1.0, float(area) / max(1.0, full_area * 0.0025))
    concavity_bonus = 0.6 if solidity < 0.90 else 0.0
    quality = (
        2.0 * center_score
        + 1.8 * size_score
        + 1.2 * min(1.5, margin)
        + 1.4 * min(0.6, max(0.0, border_contrast))
        + 0.8 * hull_vs_tri
        + 0.6 * ref_fg_ratio
        + concavity_bonus
        + 1.2 * best_tail_bonus
    )
    return (quality, heading)


def _estimate_center_chevron_heading(
    minimap_bgr: np.ndarray,
    map_ref_bgr: np.ndarray | None = None,
) -> float | None:
    """从小地图中心亮色玩家箭头估算罗盘朝向角（0=北, 90=东, 180=南, 270=西）。"""
    h, w = minimap_bgr.shape[:2]
    cx_full, cy_full = (w - 1) * 0.5, (h - 1) * 0.5
    radius = min(h, w) * 0.5

    # 仅裁剪中心 0.38R 区域做颜色与连通域分析，像素量减少约 7 倍
    roi_r = max(20, int(math.ceil(radius * 0.38)))
    x0 = max(0, int(math.floor(cx_full)) - roi_r)
    y0 = max(0, int(math.floor(cy_full)) - roi_r)
    x1 = min(w, int(math.ceil(cx_full)) + roi_r + 1)
    y1 = min(h, int(math.ceil(cy_full)) + roi_r + 1)
    roi_bgr = minimap_bgr[y0:y1, x0:x1]
    rh, rw = roi_bgr.shape[:2]
    cx = cx_full - x0
    cy = cy_full - y0

    hsv = cv2.cvtColor(roi_bgr, cv2.COLOR_BGR2HSV)
    hue, sat, val = cv2.split(hsv)

    yy, xx = np.mgrid[:rh, :rw]
    dist = np.hypot(xx - cx, yy - cy)
    # 保留圆心区域完整（不挖空中心），防止把压在正中的角色箭头切碎
    in_center = dist <= radius * 0.35

    ref_diff_roi: np.ndarray | None = None
    if map_ref_bgr is not None and map_ref_bgr.shape == minimap_bgr.shape:
        ref_roi = map_ref_bgr[y0:y1, x0:x1]
        ref_diff_roi = np.max(cv2.absdiff(roi_bgr, ref_roi), axis=2)

    # 严格浅金/奶白箭头掩码：排除低饱和度半透明白色视野锥的粘连干扰
    cream_strict = (
        (val >= 185)
        & (hue >= 12)
        & (hue <= 40)
        & (sat >= 28)
        & (sat <= 135)
        & in_center
    )
    # 宽松兜底掩码：兼容高曝光/低饱和画面或纯色合成测试图
    broad = (
        (val >= 175)
        & (sat <= 145)
        & (((hue >= 8) & (hue <= 45)) | (sat <= 35))
        & in_center
    )

    masks_to_try: list[tuple[np.ndarray, bool]] = []
    if ref_diff_roi is not None:
        # 优先叠加参考图差分，剥离紧贴箭头边缘的亮色路面/建筑像素
        masks_to_try.append((cream_strict & (ref_diff_roi >= 18), False))
    masks_to_try.append((cream_strict, True))
    if ref_diff_roi is not None:
        masks_to_try.append((broad & (ref_diff_roi >= 24), False))
    else:
        masks_to_try.append((broad, True))

    full_area = h * w
    min_area = max(14, int(round(full_area * 0.00025)))
    max_area = max(120, int(round(full_area * 0.025)))
    max_side = max(16, int(round(min(h, w) * 0.28)))

    for mask_bool, req_border in masks_to_try:
        mask_u8 = (mask_bool.astype(np.uint8)) * 255
        n_labels, labels, stats, _ = cv2.connectedComponentsWithStats(mask_u8, connectivity=8)
        candidates: list[tuple[float, float]] = []
        for idx in range(1, n_labels):
            _x, _y, bw, bh, area = (int(v) for v in stats[idx])
            if area < min_area or area > max_area or bw < 4 or bh < 4 or bw > max_side or bh > max_side:
                continue
            if max(bw, bh) / max(1, min(bw, bh)) > 2.6:
                continue
            comp = (labels == idx).astype(np.uint8) * 255
            scored = _score_chevron_component(
                comp,
                mask_u8,
                val,
                cx,
                cy,
                radius,
                full_area,
                ref_diff_roi=ref_diff_roi,
                require_dark_border=req_border,
            )
            if scored is not None:
                candidates.append(scored)
        if candidates:
            candidates.sort(reverse=True)
            return candidates[0][1]
    return None


def extract_center_heading(
    minimap_bgr: np.ndarray,
    map_ref_bgr: np.ndarray | None = None,
) -> float | None:
    """从小地图中心角色箭头（主）与半透明视野锥（兜底）估算玩家罗盘朝向（0=N, 90=E, 180=S, 270=W）。"""
    if minimap_bgr is None or minimap_bgr.size == 0:
        return None
    h, w = minimap_bgr.shape[:2]
    if h < 40 or w < 40:
        return None

    chevron_heading = _estimate_center_chevron_heading(minimap_bgr, map_ref_bgr=map_ref_bgr)
    if chevron_heading is not None:
        return chevron_heading

    # 箭头被临时遮挡时回退到 [0.12R .. 0.40R] 环带内的半透明白色视野锥估计
    cone_band, angles_deg = _heading_geometry(h, w)
    hsv = cv2.cvtColor(minimap_bgr, cv2.COLOR_BGR2HSV)
    v_f = hsv[:, :, 2].astype(np.float32)
    s_f = hsv[:, :, 1].astype(np.float32)
    h_f = hsv[:, :, 0].astype(np.float32)

    if map_ref_bgr is not None and map_ref_bgr.shape == minimap_bgr.shape:
        ref_v = cv2.cvtColor(map_ref_bgr, cv2.COLOR_BGR2HSV)[:, :, 2].astype(np.float32)
        # 按半透明白光混合逆公式估算不透明度 alpha=(V-V_ref)/(255-V_ref)，消除明暗地形导致的扇区偏心，
        # 同时截断上限并压低高饱和彩色标点权重，避免任务菱形等亮色图标抢占视野锥峰值
        alpha_est = np.clip((v_f - ref_v) / np.maximum(55.0, 255.0 - ref_v) - 0.04, 0.0, 0.45)
        neutral_factor = np.where(s_f <= 95.0, 1.0, 0.2).astype(np.float32)
        weights = (alpha_est * 255.0) * neutral_factor
    else:
        band_v = v_f[cone_band]
        if band_v.size < 32 or float(np.std(band_v)) < 5.0:
            return None
        thresh = float(np.percentile(band_v, 68))
        bright_excess = np.clip(v_f - thresh, 0.0, 65.0)
        warm_or_neutral = np.where(
            (s_f <= 75.0) | ((h_f >= 14) & (h_f <= 38) & (s_f <= 120.0)),
            1.3,
            0.35,
        ).astype(np.float32)
        weights = bright_excess * warm_or_neutral

    weights = np.where(cone_band, weights, 0.0)
    if float(weights.sum()) < 50.0:
        return None

    # 罗盘角：0=北 (0,-1), 90=东 (1,0), 180=南 (0,1), 270=西 (-1,0)
    n_bins = 72  # 每格 5 度
    hist, _ = np.histogram(angles_deg, bins=n_bins, range=(0.0, 360.0), weights=weights)

    # 19 格（95 度）升余弦匹配滤波，贴合游戏内约 90 度扇形视野锥宽度
    idx = np.arange(-9, 10, dtype=np.float64)
    kernel = 0.5 * (1.0 + np.cos(np.pi * idx / 10.0))
    padded = np.concatenate([hist[-9:], hist, hist[:9]])
    smoothed = np.convolve(padded, kernel, mode="valid")
    peak_bin = int(np.argmax(smoothed))
    peak_val = float(smoothed[peak_bin])
    if peak_val <= 0.0:
        return None
    # 拒绝无明显方向峰值的平坦分布
    mean_val = float(np.mean(smoothed))
    if mean_val > 0.0 and (peak_val / mean_val) < 1.18:
        return None

    # 在环形直方图峰值邻域做二次抛物线插值，消除 5 度量化台阶
    left_v = float(smoothed[(peak_bin - 1) % n_bins])
    right_v = float(smoothed[(peak_bin + 1) % n_bins])
    denom = left_v - 2.0 * peak_val + right_v
    sub = float(np.clip(0.5 * (left_v - right_v) / denom, -0.5, 0.5)) if abs(denom) > 1e-6 else 0.0
    return float(((peak_bin + 0.5 + sub) * (360.0 / n_bins)) % 360.0)


def _rotate_image(img: np.ndarray, angle_deg: float) -> np.ndarray:
    h, w = img.shape[:2]
    M = cv2.getRotationMatrix2D((w * 0.5, h * 0.5), angle_deg, 1.0)
    return cv2.warpAffine(img, M, (w, h), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)


def _match_masked_patch(
    search_gray: np.ndarray,
    search_edges: np.ndarray,
    mini_gray: np.ndarray,
    mini_edges: np.ndarray,
    scale: float,
    angle_deg: float = 0.0,
    include_edges: bool = True,
) -> tuple[float, float, float]:
    """Match resized/masked minimap onto search crop. Returns (score, rel_cx, rel_cy)."""
    mh, mw = mini_gray.shape[:2]
    full_side = max(24, int(round(min(mh, mw) * scale)))
    sh, sw = search_gray.shape[:2]
    if full_side >= sh or full_side >= sw:
        return (-1.0, 0.0, 0.0)

    # Downsample large templates/windows by 0.5x.  Smaller templates retain
    # full-resolution matching because their sparse map detail benefits from
    # the extra spatial precision.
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
    if abs(angle_deg) > 0.5:
        tpl_g = _rotate_image(tpl_g, angle_deg)
        tpl_e = _rotate_image(tpl_e, angle_deg)

    mask = build_annular_mask(side)
    ring_vals = tpl_g[mask > 0]
    if ring_vals.size < 32 or float(np.std(ring_vals)) < 6.0:
        return (0.0, 0.0, 0.0)

    res_g = cv2.matchTemplate(sg, tpl_g, cv2.TM_CCOEFF_NORMED, mask=mask)
    res_g = np.nan_to_num(res_g, nan=-1.0, posinf=-1.0, neginf=-1.0)
    if include_edges:
        res_e = cv2.matchTemplate(se, tpl_e, cv2.TM_CCOEFF_NORMED, mask=mask)
        res_e = np.nan_to_num(res_e, nan=-1.0, posinf=-1.0, neginf=-1.0)
        blended = 0.72 * res_g + 0.28 * res_e
    else:
        # Grayscale-only coarse scans halve the number of expensive template
        # correlations.  Edge correlation is restored during refinement where
        # the candidate scale is already localized.
        blended = res_g
    _, max_val, _, max_loc = cv2.minMaxLoc(blended)
    if not math.isfinite(max_val):
        return (0.0, 0.0, 0.0)

    # Refine the integer template peak with a local quadratic fit.  This is
    # inexpensive and removes most of the 1px/0.5px jitter from map coordinates
    # when the minimap moves slowly.
    sub_x = 0.0
    sub_y = 0.0
    px, py = max_loc
    if 0 < px < blended.shape[1] - 1:
        left, peak, right = (float(blended[py, px - 1]), float(blended[py, px]), float(blended[py, px + 1]))
        denom = left - 2.0 * peak + right
        if abs(denom) > 1e-6:
            sub_x = float(np.clip(0.5 * (left - right) / denom, -0.5, 0.5))
    if 0 < py < blended.shape[0] - 1:
        top, peak, bottom = (float(blended[py - 1, px]), float(blended[py, px]), float(blended[py + 1, px]))
        denom = top - 2.0 * peak + bottom
        if abs(denom) > 1e-6:
            sub_y = float(np.clip(0.5 * (top - bottom) / denom, -0.5, 0.5))

    inv_ds = 1.0 / ds
    rel_cx = (float(max_loc[0]) + sub_x + side * 0.5) * inv_ds
    rel_cy = (float(max_loc[1]) + sub_y + side * 0.5) * inv_ds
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
        mini_edges = compute_edge_map(mini_gray)
        # Avoid an expensive scale sweep for a transition/occluded frame.  A
        # usable minimap always has either grayscale contrast or a small amount
        # of structure in its annular play area.
        if float(np.std(mini_gray)) < 3.0 and int(cv2.countNonZero(mini_edges)) < 16:
            return fail
        search_g, search_e, ox, oy = self._crop_search(anchor_x, anchor_y, half_size=450)
        if search_g.shape[0] < 100 or search_g.shape[1] < 100:
            return fail

        # De-rotation angle: facing East (90 deg) puts North left (+90 CCW), so rotate -90 CW to restore North-up.
        derot_angle = -float(hint_heading) if mode == "rotating" else 0.0

        best_score = -1.0
        best_scale = 1.0
        best_xy = (anchor_x, anchor_y)
        # Keep a 0.10 coarse step because small minimaps can have a narrow score
        # peak.  The refinement pass is intentionally sparse, reducing the old
        # 36 template matches to about 30 without sacrificing that peak.
        for s in np.arange(0.55, 2.86, 0.10):
            score, rcx, rcy = _match_masked_patch(
                search_g,
                search_e,
                mini_gray,
                mini_edges,
                float(s),
                derot_angle,
                include_edges=False,
            )
            if score > best_score:
                best_score = score
                best_scale = float(s)
                best_xy = (ox + rcx, oy + rcy)

        lo = max(0.45, best_scale - 0.12)
        hi = min(3.20, best_scale + 0.12)
        for s in np.arange(lo, hi + 1e-6, 0.03):
            score, rcx, rcy = _match_masked_patch(
                search_g, search_e, mini_gray, mini_edges, float(s), derot_angle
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
        if float(np.std(mini_gray)) < 3.0 and int(cv2.countNonZero(mini_edges)) < 16:
            return MinimapTrackResult(False, prev_x, prev_y, prev_heading, 0.0, scale)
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
            score, rcx, rcy = _match_masked_patch(search_g, search_e, mini_gray, mini_edges, scale, derot)
            if score > best_score:
                best_score = score
                best_xy = (ox + rcx, oy + rcy)
                best_scale = scale
                best_angle = ang

        # Multi-scale fallback for subtle mount/sprint zoom drift.
        if best_score < 0.62:
            derot = -best_angle if mode == "rotating" else 0.0
            for mult in (0.92, 1.08):
                cand_scale = scale * mult
                score, rcx, rcy = _match_masked_patch(
                    search_g, search_e, mini_gray, mini_edges, cand_scale, derot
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

    def estimate_heading(
        self,
        minimap_bgr: np.ndarray,
        map_x: float,
        map_y: float,
        scale: float,
    ) -> float | None:
        """在不执行模板匹配的情况下轻量估算当前位置处的玩家朝向（供原地转身使用）。"""
        if minimap_bgr is None or minimap_bgr.size == 0:
            return None
        ref_patch = self._extract_aligned_ref(map_x, map_y, scale, minimap_bgr.shape[:2])
        return extract_center_heading(minimap_bgr, map_ref_bgr=ref_patch)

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
