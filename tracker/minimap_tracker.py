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
    map_rot_deg: float = 0.0


@dataclass(frozen=True)
class MinimapTrackResult:
    valid: bool
    map_x: float
    map_y: float
    heading_deg: float | None
    confidence: float
    used_scale: float
    used_mode: str = "north_up"
    map_rot_deg: float = 0.0


@dataclass(frozen=True)
class GlobalMinimapMatch:
    matched: bool
    map_x: float
    map_y: float
    scale: float
    mode: str
    confidence: float
    margin: float
    heading_deg: float | None = None
    map_rot_deg: float = 0.0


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


def _fast_coarse_angle_sweep(
    search_gray: np.ndarray,
    mini_gray: np.ndarray,
    scale: float,
    angles_deg: tuple[float, ...] | list[float],
    target_side: int = 56,
) -> tuple[float, float, float, float]:
    """在降采样灰度空间高速扫描 360° 旋转角，返回 (最高得分, 旋转角, 相对圆心x, 相对圆心y)。

    供锁定玩家视角模式的初锁标定、大角度甩视角找回以及 auto 模式实时探测使用。
    """
    mh, mw = mini_gray.shape[:2]
    full_side = max(24, int(round(min(mh, mw) * scale)))
    sh, sw = search_gray.shape[:2]
    if full_side >= sh or full_side >= sw:
        return (-1.0, 0.0, 0.0, 0.0)

    ds = min(1.0, float(target_side) / float(full_side))
    side = max(24, int(round(full_side * ds)))
    if ds < 1.0:
        s_w = max(side + 2, int(round(sw * ds)))
        s_h = max(side + 2, int(round(sh * ds)))
        sg = cv2.resize(search_gray, (s_w, s_h), interpolation=cv2.INTER_AREA)
    else:
        sg = search_gray
    if side >= sg.shape[0] or side >= sg.shape[1]:
        return (-1.0, 0.0, 0.0, 0.0)

    interp = cv2.INTER_AREA if side < min(mh, mw) else cv2.INTER_LINEAR
    base_tpl = cv2.resize(mini_gray, (side, side), interpolation=interp)
    mask = build_annular_mask(side)
    ring_vals = base_tpl[mask > 0]
    if ring_vals.size < 32 or float(np.std(ring_vals)) < 6.0:
        return (0.0, 0.0, 0.0, 0.0)

    best_score = -1.0
    best_ang = 0.0
    best_loc = (0, 0)
    for ang in angles_deg:
        derot = -float(ang)
        tpl = _rotate_image(base_tpl, derot) if abs(derot) > 0.5 else base_tpl
        res = cv2.matchTemplate(sg, tpl, cv2.TM_CCOEFF_NORMED, mask=mask)
        res = np.nan_to_num(res, nan=-1.0, posinf=-1.0, neginf=-1.0)
        _, max_val, _, max_loc = cv2.minMaxLoc(res)
        if math.isfinite(max_val) and max_val > best_score:
            best_score = float(max_val)
            best_ang = float(ang) % 360.0
            best_loc = max_loc

    inv_ds = 1.0 / ds
    rel_cx = (float(best_loc[0]) + side * 0.5) * inv_ds
    rel_cy = (float(best_loc[1]) + side * 0.5) * inv_ds
    return (best_score, best_ang, rel_cx, rel_cy)


def _refine_angle_and_pos(
    search_g: np.ndarray,
    search_e: np.ndarray,
    mini_g: np.ndarray,
    mini_e: np.ndarray,
    scale: float,
    center_angle_deg: float,
    coarse_rcx: float | None = None,
    coarse_rcy: float | None = None,
) -> tuple[float, float, float, float]:
    """两级角度与位置精修：先用 44px 宽峰粗扫锁定到 ±1.5°，再在紧裁剪子窗做 ±2.5° 全分辨率亚度精修。

    实测高细节城市场景小地图的全分辨率旋转峰半高宽仅约 ±4.5°（±6° 即跌破 0.36），
    而 44px 降采样灰度图的峰宽可达 ±9°。先在 44px 空间以 3° 步长逼近峰值与粗位置，
    再仅对粗位置 ±28px 子窗执行全分辨率灰度+边缘精修，兼顾 0 失锁与 ~18ms/帧高帧率。
    """
    # 第一级：44px 降采样空间 ±6°（步长 3°）收敛到真峰 ±1.5° 以内
    c_angles = [(center_angle_deg + da) % 360.0 for da in (-6.0, -3.0, 0.0, 3.0, 6.0)]
    _, best_c, c_rcx, c_rcy = _fast_coarse_angle_sweep(search_g, mini_g, scale, c_angles, target_side=44)
    if (c_rcx <= 0.0 and c_rcy <= 0.0) and coarse_rcx is not None and coarse_rcy is not None:
        c_rcx, c_rcy = coarse_rcx, coarse_rcy

    # 在粗定位中心周围裁出紧凑子窗（半宽 = 模板半宽 + 28px），将全分辨率匹配计算量压低 4~5 倍
    mh, mw = mini_g.shape[:2]
    full_side = max(24, int(round(min(mh, mw) * scale)))
    sh, sw = search_g.shape[:2]
    if c_rcx > 0.0 or c_rcy > 0.0:
        sub_half = int(math.ceil(full_side * 0.5)) + 28
        sx0 = max(0, int(round(c_rcx)) - sub_half)
        sy0 = max(0, int(round(c_rcy)) - sub_half)
        sx1 = min(sw, int(round(c_rcx)) + sub_half)
        sy1 = min(sh, int(round(c_rcy)) + sub_half)
        if (sx1 - sx0) > full_side + 4 and (sy1 - sy0) > full_side + 4:
            sub_g = search_g[sy0:sy1, sx0:sx1]
            sub_e = search_e[sy0:sy1, sx0:sx1]
        else:
            sx0, sy0 = 0, 0
            sub_g, sub_e = search_g, search_e
    else:
        sx0, sy0 = 0, 0
        sub_g, sub_e = search_g, search_e

    # 第二级：紧子窗全分辨率 ±2.5° 三点精修，若峰值落在边界则自动外扩一步（±5°）
    vals: list[tuple[float, float, float, float]] = []
    best_i = 0
    best_sc = -1e9
    for idx, da in enumerate((-2.5, 0.0, 2.5)):
        cand = (best_c + da) % 360.0
        sc, rcx, rcy = _match_masked_patch(sub_g, sub_e, mini_g, mini_e, scale, -cand, include_edges=True)
        vals.append((sc, cand, sx0 + rcx, sy0 + rcy))
        if sc > best_sc:
            best_sc = sc
            best_i = idx

    if best_i == 0:
        cand = (best_c - 5.0) % 360.0
        sc, rcx, rcy = _match_masked_patch(sub_g, sub_e, mini_g, mini_e, scale, -cand, include_edges=True)
        vals.insert(0, (sc, cand, sx0 + rcx, sy0 + rcy))
        if sc > best_sc:
            best_sc = sc
            best_i = 0
        else:
            best_i = 1
    elif best_i == len(vals) - 1:
        cand = (best_c + 5.0) % 360.0
        sc, rcx, rcy = _match_masked_patch(sub_g, sub_e, mini_g, mini_e, scale, -cand, include_edges=True)
        vals.append((sc, cand, sx0 + rcx, sy0 + rcy))
        if sc > best_sc:
            best_sc = sc
            best_i = len(vals) - 1

    best_ang = vals[best_i][1]
    best_rcx = vals[best_i][2]
    best_rcy = vals[best_i][3]
    if 0 < best_i < len(vals) - 1:
        l_sc, c_sc, r_sc = vals[best_i - 1][0], vals[best_i][0], vals[best_i + 1][0]
        denom = l_sc - 2.0 * c_sc + r_sc
        if abs(denom) > 1e-6:
            sub_da = float(np.clip(0.5 * (l_sc - r_sc) / denom, -0.5, 0.5)) * 2.5
            best_ang = (best_ang + sub_da) % 360.0
    return (best_sc, best_ang % 360.0, best_rcx, best_rcy)


# 10° 步长（36 个角度）配合 44px 降采样宽峰，任意真实角度距最近网格点不超过 5°，彻底杜绝落入窄峰波谷
_FULL_360_COARSE_ANGLES: tuple[float, ...] = tuple(float(a) for a in range(0, 360, 10))
_LOCAL_ROT_COARSE_OFFSETS: tuple[float, ...] = tuple(float(a) for a in range(-36, 37, 6))
_CALIBRATE_COARSE_SCALES: tuple[float, ...] = (0.55, 0.66, 0.79, 0.95, 1.14, 1.37, 1.64, 1.97, 2.36, 2.80)
_CALIBRATE_ANCHOR_MARGIN_PX = 140


def _min_angle_from_north(angle_deg: float) -> float:
    """计算旋转角偏离正北 0° 的最小绝对夹角（0..180°）。"""
    a = angle_deg % 360.0
    return min(a, 360.0 - a)


class MinimapTracker:
    """自动标定与局部追踪器：同时兼容固定朝北（north_up）与锁定玩家视角旋转（rotating）小地图。"""

    def __init__(self, assets: MapAssets, confidence_threshold: float = 0.42) -> None:
        self._assets = assets
        self._conf_thresh = confidence_threshold
        # 按 (id(gray), ds) 惰性缓存低倍率全图灰度图，供免按 M 键的全局直接锁点复用
        self._global_gray_cache: dict[tuple[int, float], np.ndarray] = {}

    def update_assets(self, assets: MapAssets) -> None:
        """热更新 map.webp 时原子替换 MapAssets 引用并清空低倍率全图缓存。"""
        self._assets = assets
        self._global_gray_cache.clear()

    def _get_global_gray(self, ds: float) -> np.ndarray:
        """获取指定降采样倍率的全局灰度底图（内存 < 2MB，仅首次构建）。"""
        gray = self._assets.gray
        key = (id(gray), ds)
        cached = self._global_gray_cache.get(key)
        if cached is not None:
            return cached
        sw = max(64, int(round(gray.shape[1] * ds)))
        sh = max(64, int(round(gray.shape[0] * ds)))
        resized = cv2.resize(gray, (sw, sh), interpolation=cv2.INTER_AREA)
        self._global_gray_cache[key] = resized
        return resized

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

    def _crop_for_scale(
        self,
        anchor_x: float,
        anchor_y: float,
        mini_side: int,
        scale: float,
        margin_px: int = _CALIBRATE_ANCHOR_MARGIN_PX,
    ) -> tuple[np.ndarray, np.ndarray, int, int]:
        """按当前尺度动态裁剪搜索窗，保证匹配中心严格约束在锚点 ±margin_px 内，杜绝远距离假街角误锁。"""
        half = min(450, max(100, int(math.ceil(mini_side * scale * 0.5)) + margin_px))
        return self._crop_search(anchor_x, anchor_y, half_size=half)

    def _calibrate_fixed_angle(
        self,
        anchor_x: float,
        anchor_y: float,
        mini_gray: np.ndarray,
        mini_edges: np.ndarray,
        derot_angle: float,
    ) -> tuple[float, float, float, float]:
        """在固定去旋转角下执行粗到精尺度扫描，返回 (score, scale, map_x, map_y)。"""
        mini_side = min(mini_gray.shape[:2])
        best_score = -1.0
        best_scale = 1.0
        best_xy = (anchor_x, anchor_y)
        for s in np.arange(0.55, 2.86, 0.10):
            sg, se, ox, oy = self._crop_for_scale(anchor_x, anchor_y, mini_side, float(s))
            if sg.shape[0] < 60 or sg.shape[1] < 60:
                continue
            score, rcx, rcy = _match_masked_patch(
                sg,
                se,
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
            sg, se, ox, oy = self._crop_for_scale(anchor_x, anchor_y, mini_side, float(s))
            if sg.shape[0] < 60 or sg.shape[1] < 60:
                continue
            score, rcx, rcy = _match_masked_patch(
                sg, se, mini_gray, mini_edges, float(s), derot_angle
            )
            if score > best_score:
                best_score = score
                best_scale = float(s)
                best_xy = (ox + rcx, oy + rcy)
        return (best_score, best_scale, best_xy[0], best_xy[1])

    def _calibrate_rotating_360(
        self,
        anchor_x: float,
        anchor_y: float,
        mini_gray: np.ndarray,
        mini_edges: np.ndarray,
        hint_heading: float = 0.0,
    ) -> tuple[float, float, float, float, float]:
        """在未知缩放与 0~360° 旋转角下完成锁定视角小地图标定，返回 (score, scale, map_x, map_y, map_rot_deg)。"""
        mini_side = min(mini_gray.shape[:2])

        # 若调用方提供有效先验朝向，先尝试一次固定角快速标定；命中高分则省去全 360° 粗扫
        best_c_sc = -1.0
        best_c_scale = 1.0
        best_c_ang = float(hint_heading) % 360.0
        if abs(hint_heading) > 0.5:
            h_sc, h_scale, h_x, h_y = self._calibrate_fixed_angle(
                anchor_x, anchor_y, mini_gray, mini_edges, -best_c_ang
            )
            if h_sc >= 0.72:
                sg, se, ox, oy = self._crop_for_scale(anchor_x, anchor_y, mini_side, h_scale)
                f_sc, f_ang, f_rcx, f_rcy = _refine_angle_and_pos(
                    sg, se, mini_gray, mini_edges, h_scale, best_c_ang, h_x - ox, h_y - oy
                )
                if f_sc >= h_sc:
                    return (f_sc, h_scale, ox + f_rcx, oy + f_rcy, f_ang)
                return (h_sc, h_scale, h_x, h_y, best_c_ang)

        for s in _CALIBRATE_COARSE_SCALES:
            sg, _se, _ox, _oy = self._crop_for_scale(anchor_x, anchor_y, mini_side, float(s))
            if sg.shape[0] < 60 or sg.shape[1] < 60:
                continue
            sc, ang, _rcx, _rcy = _fast_coarse_angle_sweep(
                sg, mini_gray, float(s), _FULL_360_COARSE_ANGLES, target_side=44
            )
            if sc > best_c_sc:
                best_c_sc = sc
                best_c_scale = float(s)
                best_c_ang = ang

        # 在粗选尺度下先做 44px 空间 ±6°（步长 3°）微调，确保角度误差 < 1.5° 后再扫精细缩放
        sg_c, _se_c, _ox_c, _oy_c = self._crop_for_scale(anchor_x, anchor_y, mini_side, best_c_scale)
        if sg_c.shape[0] < 60 or sg_c.shape[1] < 60:
            return (-1.0, 1.0, anchor_x, anchor_y, 0.0)
        pre_angles = [(best_c_ang + da) % 360.0 for da in (-6.0, -3.0, 0.0, 3.0, 6.0)]
        _, best_c_ang, _, _ = _fast_coarse_angle_sweep(
            sg_c, mini_gray, best_c_scale, pre_angles, target_side=44
        )

        # 在粗选角度下精细扫描缩放比例
        lo = max(0.45, best_c_scale * 0.84)
        hi = min(3.20, best_c_scale * 1.16)
        fine_scale = best_c_scale
        fine_sc = -1.0
        fine_xy = (anchor_x, anchor_y)
        for s in np.arange(lo, hi + 1e-6, 0.04):
            sg, se, ox, oy = self._crop_for_scale(anchor_x, anchor_y, mini_side, float(s))
            if sg.shape[0] < 60 or sg.shape[1] < 60:
                continue
            sc, rcx, rcy = _match_masked_patch(
                sg, se, mini_gray, mini_edges, float(s), -best_c_ang, include_edges=False
            )
            if sc > fine_sc:
                fine_sc = sc
                fine_scale = float(s)
                fine_xy = (ox + rcx, oy + rcy)

        sg_f, se_f, ox_f, oy_f = self._crop_for_scale(anchor_x, anchor_y, mini_side, fine_scale)
        final_sc, final_ang, rcx, rcy = _refine_angle_and_pos(
            sg_f, se_f, mini_gray, mini_edges, fine_scale, best_c_ang, fine_xy[0] - ox_f, fine_xy[1] - oy_f
        )
        return (final_sc, fine_scale, ox_f + rcx, oy_f + rcy, final_ang)

    def calibrate(
        self,
        minimap_bgr: np.ndarray,
        anchor_x: float,
        anchor_y: float,
        mode: str = "north_up",
        hint_heading: float = 0.0,
    ) -> MinimapCalibration:
        req_mode = str(mode or "north_up").strip().lower()
        if req_mode not in ("auto", "north_up", "rotating"):
            req_mode = "auto"
        fallback_mode = "rotating" if req_mode == "rotating" else "north_up"
        fail = MinimapCalibration(False, 1.0, fallback_mode, 0.0, anchor_x, anchor_y, None, 0.0)
        if minimap_bgr is None or minimap_bgr.size == 0:
            return fail

        mini_gray = cv2.cvtColor(minimap_bgr, cv2.COLOR_BGR2GRAY)
        mini_edges = compute_edge_map(mini_gray)
        # 跳过纯黑/过场/全遮挡帧，避免无意义的尺度扫描
        if float(np.std(mini_gray)) < 3.0 and int(cv2.countNonZero(mini_edges)) < 16:
            return fail

        if req_mode == "rotating":
            best_score, best_scale, map_x, map_y, map_rot = self._calibrate_rotating_360(
                anchor_x, anchor_y, mini_gray, mini_edges, hint_heading=hint_heading
            )
            success = best_score >= self._conf_thresh
            heading = (
                self._extract_world_heading(minimap_bgr, map_x, map_y, best_scale, "rotating", map_rot)
                if success
                else None
            )
            return MinimapCalibration(
                success=success,
                scale=best_scale,
                mode="rotating",
                confidence=max(0.0, best_score),
                map_x=map_x,
                map_y=map_y,
                heading_deg=heading,
                map_rot_deg=map_rot if success else 0.0,
            )

        # north_up 与 auto 优先尝试 0°（正北朝上）快速标定
        best_score, best_scale, map_x, map_y = self._calibrate_fixed_angle(
            anchor_x, anchor_y, mini_gray, mini_edges, derot_angle=0.0
        )
        detected_mode = "north_up"
        map_rot = 0.0

        # auto 模式下若 0° 未达到高置信度，则执行 360° 旋转探测以自动兼容锁定玩家视角小地图
        if req_mode == "auto" and best_score < 0.58:
            r_score, r_scale, r_x, r_y, r_rot = self._calibrate_rotating_360(
                anchor_x, anchor_y, mini_gray, mini_edges, hint_heading=hint_heading
            )
            if (
                r_score >= self._conf_thresh
                and r_score > best_score + 0.08
                and _min_angle_from_north(r_rot) > 10.0
            ):
                best_score, best_scale, map_x, map_y, map_rot = r_score, r_scale, r_x, r_y, r_rot
                detected_mode = "rotating"

        success = best_score >= self._conf_thresh
        heading: float | None = None
        if success:
            heading = self._extract_world_heading(
                minimap_bgr, map_x, map_y, best_scale, detected_mode, map_rot
            )

        return MinimapCalibration(
            success=success,
            scale=best_scale,
            mode=detected_mode,
            confidence=max(0.0, best_score),
            map_x=map_x,
            map_y=map_y,
            heading_deg=heading,
            map_rot_deg=map_rot,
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
        prev_map_rot: float | None = None,
        allow_auto_rotate: bool = False,
    ) -> MinimapTrackResult:
        active_mode = "rotating" if mode == "rotating" else "north_up"
        base_rot = (
            float(prev_map_rot) % 360.0
            if prev_map_rot is not None
            else (float(prev_heading) % 360.0 if (active_mode == "rotating" and prev_heading is not None) else 0.0)
        )
        if minimap_bgr is None or minimap_bgr.size == 0:
            return MinimapTrackResult(False, prev_x, prev_y, prev_heading, 0.0, scale, active_mode, base_rot)

        mini_gray = cv2.cvtColor(minimap_bgr, cv2.COLOR_BGR2GRAY)
        mini_edges = compute_edge_map(mini_gray)
        if float(np.std(mini_gray)) < 3.0 and int(cv2.countNonZero(mini_edges)) < 16:
            return MinimapTrackResult(False, prev_x, prev_y, prev_heading, 0.0, scale, active_mode, base_rot)

        mh, mw = mini_gray.shape[:2]
        # 确保局部搜索窗始终大于模板尺寸并留足位移余量，避免大缩放比下被窗口截断
        effective_half = max(search_radius, int(round(min(mh, mw) * scale * 0.5)) + 64)
        search_g, search_e, ox, oy = self._crop_search(prev_x, prev_y, half_size=effective_half)
        if search_g.shape[0] < 60 or search_g.shape[1] < 60:
            return MinimapTrackResult(False, prev_x, prev_y, prev_heading, 0.0, scale, active_mode, base_rot)

        best_score = -1.0
        best_xy = (prev_x, prev_y)
        best_scale = scale
        best_rot = base_rot if active_mode == "rotating" else 0.0
        used_mode = active_mode

        if active_mode == "rotating":
            # 1. 常规帧在 44px 宽峰空间内搜索 ±36°（步长 6°，约 2ms），确保绝不掉入窄峰波谷
            local_angles = [(base_rot + da) % 360.0 for da in _LOCAL_ROT_COARSE_OFFSETS]
            c_sc, c_ang, c_rcx, c_rcy = _fast_coarse_angle_sweep(
                search_g, mini_gray, scale, local_angles, target_side=44
            )

            # 2. 快速甩视角兜底：若局部粗扫得分 < 0.58，执行 360°（步长 10°，约 5ms）全周找回任意角度突变
            if c_sc < 0.58:
                f_sc, f_ang, f_rcx, f_rcy = _fast_coarse_angle_sweep(
                    search_g, mini_gray, scale, _FULL_360_COARSE_ANGLES, target_side=44
                )
                if f_sc > c_sc:
                    c_sc, c_ang, c_rcx, c_rcy = f_sc, f_ang, f_rcx, f_rcy

            # 3. 紧窗全分辨率亚度精修（±2.5° + 抛物线插值，约 15ms），总耗时 ~18-20ms/帧
            if c_sc >= 0.30:
                r_sc, r_ang, r_rcx, r_rcy = _refine_angle_and_pos(
                    search_g, search_e, mini_gray, mini_edges, scale, c_ang, c_rcx, c_rcy
                )
                best_score = r_sc
                best_xy = (ox + r_rcx, oy + r_rcy)
                best_rot = r_ang
        else:
            score, rcx, rcy = _match_masked_patch(search_g, search_e, mini_gray, mini_edges, scale, 0.0)
            best_score = score
            best_xy = (ox + rcx, oy + rcy)

        # 微缩放兜底（应对骑乘/疾跑时的轻微视野缩放）
        if best_score < 0.62:
            derot = -best_rot if used_mode == "rotating" else 0.0
            for mult in (0.92, 1.08):
                cand_scale = scale * mult
                score, rcx, rcy = _match_masked_patch(
                    search_g, search_e, mini_gray, mini_edges, cand_scale, derot
                )
                if score > best_score:
                    best_score = score
                    best_xy = (ox + rcx, oy + rcy)
                    best_scale = cand_scale

        # auto 模式无缝切换：当前按 north_up 失配时，做一次 5ms 的 44px 360° 探测，
        # 若玩家在游戏内开启了“锁定玩家视角”且旋转匹配显著胜出，则当帧自动切入 rotating 模式
        if active_mode == "north_up" and allow_auto_rotate and best_score < self._conf_thresh:
            c_sc, c_ang, c_rcx, c_rcy = _fast_coarse_angle_sweep(
                search_g, mini_gray, scale, _FULL_360_COARSE_ANGLES, target_side=44
            )
            if c_sc >= 0.38 and _min_angle_from_north(c_ang) > 12.0:
                r_sc, r_ang, r_rcx, r_rcy = _refine_angle_and_pos(
                    search_g, search_e, mini_gray, mini_edges, scale, c_ang, c_rcx, c_rcy
                )
                if (
                    r_sc >= max(self._conf_thresh + 0.06, 0.48)
                    and r_sc > best_score + 0.10
                    and _min_angle_from_north(r_ang) > 12.0
                ):
                    best_score = r_sc
                    best_xy = (ox + r_rcx, oy + r_rcy)
                    best_scale = scale
                    best_rot = r_ang
                    used_mode = "rotating"

        valid = best_score >= self._conf_thresh
        heading: float | None = prev_heading
        if valid:
            heading = self._extract_world_heading(
                minimap_bgr, best_xy[0], best_xy[1], best_scale, used_mode, best_rot
            )
        return MinimapTrackResult(
            valid=valid,
            map_x=best_xy[0] if valid else prev_x,
            map_y=best_xy[1] if valid else prev_y,
            heading_deg=heading,
            confidence=max(0.0, best_score),
            used_scale=best_scale,
            used_mode=used_mode,
            map_rot_deg=best_rot if (valid and used_mode == "rotating") else 0.0,
        )

    def _extract_world_heading(
        self,
        minimap_bgr: np.ndarray,
        map_x: float,
        map_y: float,
        scale: float,
        mode: str,
        map_rot_deg: float,
    ) -> float | None:
        """统一计算世界罗盘朝向角。

        - north_up：直接从小地图中心箭头（主）与视野锥（兜底）提取世界朝向。
        - rotating：先将参考底图按 +map_rot_deg 对齐到当前旋转小地图，再提取中心箭头相对角：
          * 镜头锁定旋转小地图（角色可相对镜头独立转向）：world = (map_rot_deg + chevron_local) % 360
          * 角色锁定旋转小地图（中心箭头恒指 0° 正上）：world = (map_rot_deg + 0°) % 360 = map_rot_deg
          * 中心箭头被遮挡时自动回退到 map_rot_deg。
        """
        if mode == "rotating":
            ref_patch = self._extract_aligned_ref(
                map_x, map_y, scale, minimap_bgr.shape[:2], map_rot_deg=map_rot_deg
            )
            local_chevron = _estimate_center_chevron_heading(minimap_bgr, map_ref_bgr=ref_patch)
            if local_chevron is not None:
                return float((map_rot_deg + local_chevron) % 360.0)
            return float(map_rot_deg % 360.0)

        ref_patch = self._extract_aligned_ref(map_x, map_y, scale, minimap_bgr.shape[:2])
        return extract_center_heading(minimap_bgr, map_ref_bgr=ref_patch)

    def locate_global(
        self,
        minimap_bgr: np.ndarray,
        scale: float | None = None,
        mode: str = "auto",
    ) -> GlobalMinimapMatch:
        """免按 M 键在 6144×4096 全图上直接通过小地图定位玩家坐标、比例与旋转角。

        - 先执行 0°（固定朝北）快速全局搜索（已知比例约 45ms）；若已达到高置信度唯一峰直接返回。
        - 若模式为 rotating，或 auto 模式下 0° 未达高置信度，再执行 360°（步长 10°）全图旋转搜索。
        - 采用全分辨率灰度+边缘复核与全图次优峰唯一性间隔双重门控，杜绝室内/菜单/纯色画面误锁。
        """
        req_mode = str(mode or "auto").strip().lower()
        if req_mode not in ("auto", "north_up", "rotating"):
            req_mode = "auto"
        fail_mode = "rotating" if req_mode == "rotating" else "north_up"
        fail = GlobalMinimapMatch(False, 0.0, 0.0, float(scale or 1.0), fail_mode, 0.0, 0.0, None, 0.0)
        if minimap_bgr is None or minimap_bgr.size == 0:
            return fail
        mh, mw = minimap_bgr.shape[:2]
        if mh < 40 or mw < 40:
            return fail

        mini_gray = cv2.cvtColor(minimap_bgr, cv2.COLOR_BGR2GRAY)
        mini_edges = compute_edge_map(mini_gray)
        # 跳过纯黑、过场、单调 UI 界面等低纹理帧，避免无意义的全局搜索
        if float(np.std(mini_gray)) < 8.0 or int(cv2.countNonZero(mini_edges)) < 24:
            return fail

        mini_side = min(mh, mw)
        has_known_scale = scale is not None and 0.35 <= float(scale) <= 3.50
        if has_known_scale:
            candidate_scales: tuple[float, ...] = (float(scale),)
        else:
            # 白银之城小地图在不同分辨率下世界视野跨度近似恒定（~255 底图像素），取 3 个先验比例覆盖
            est = float(np.clip(255.0 / max(1.0, float(mini_side)), 0.45, 2.80))
            candidate_scales = tuple(
                sorted({round(float(np.clip(est * m, 0.45, 2.85)), 3) for m in (0.86, 1.00, 1.15)})
            )

        def _second_peak_in_map(res: np.ndarray, loc1: tuple[int, int], suppress_r: int) -> float:
            rh, rw = res.shape[:2]
            x0 = max(0, loc1[0] - suppress_r)
            y0 = max(0, loc1[1] - suppress_r)
            x1 = min(rw, loc1[0] + suppress_r + 1)
            y1 = min(rh, loc1[1] + suppress_r + 1)
            work = res.copy()
            work[y0:y1, x0:x1] = -1.0
            _, v2, _, _ = cv2.minMaxLoc(work)
            return float(v2) if math.isfinite(v2) and v2 > 0.0 else 0.0

        def _refine_scale_near(
            gx: float, gy: float, init_scale: float, ang_deg: float, is_rotating: bool
        ) -> tuple[float, float, float, float, float]:
            """在粗命中位置做全分辨率复核；若初始未知比例，则顺带微调精细比例。"""
            scales_to_check = (
                (init_scale,)
                if has_known_scale
                else tuple(
                    float(np.clip(init_scale * m, 0.45, 3.20)) for m in (0.92, 0.96, 1.00, 1.04, 1.08)
                )
            )
            best_f_sc = -1.0
            best_f_scale = init_scale
            best_f_x = gx
            best_f_y = gy
            best_f_ang = ang_deg
            for s_try in scales_to_check:
                sg, se, ox, oy = self._crop_for_scale(gx, gy, mini_side, s_try, margin_px=100)
                if sg.shape[0] < 60 or sg.shape[1] < 60:
                    continue
                if is_rotating:
                    sc, f_ang, rcx, rcy = _refine_angle_and_pos(
                        sg, se, mini_gray, mini_edges, s_try, ang_deg, gx - ox, gy - oy
                    )
                else:
                    sc, rcx, rcy = _match_masked_patch(
                        sg, se, mini_gray, mini_edges, s_try, 0.0, include_edges=True
                    )
                    f_ang = 0.0
                if sc > best_f_sc:
                    best_f_sc = sc
                    best_f_scale = s_try
                    best_f_x = ox + rcx
                    best_f_y = oy + rcy
                    best_f_ang = f_ang
            return (best_f_sc, best_f_scale, best_f_x, best_f_y, best_f_ang)

        # 阶段 A：0° 固定朝北全图快速搜索（约 45ms/比例）
        north_best: tuple[float, float, float, float, float] | None = None  # (full_sc, margin, scale, x, y)
        if req_mode in ("auto", "north_up"):
            ds_n = 0.20
            map_n = self._get_global_gray(ds_n)
            c_best = (-1.0, 0.0, 1.0, 0.0, 0.0)  # (c_sc, margin, scale, gx, gy)
            for s_cand in candidate_scales:
                side = max(24, int(round(mini_side * s_cand * ds_n)))
                if side >= map_n.shape[0] or side >= map_n.shape[1]:
                    continue
                tpl = cv2.resize(mini_gray, (side, side), interpolation=cv2.INTER_AREA)
                mask = build_annular_mask(side)
                ring_vals = tpl[mask > 0]
                if ring_vals.size < 32 or float(np.std(ring_vals)) < 10.0:
                    continue
                res = cv2.matchTemplate(map_n, tpl, cv2.TM_CCOEFF_NORMED, mask=mask)
                res = np.nan_to_num(res, nan=-1.0, posinf=-1.0, neginf=-1.0)
                _, v1, _, loc1 = cv2.minMaxLoc(res)
                if not math.isfinite(v1) or v1 <= c_best[0]:
                    continue
                v2 = _second_peak_in_map(res, loc1, suppress_r=max(12, int(round(side * 0.8))))
                gx = (float(loc1[0]) + side * 0.5) / ds_n
                gy = (float(loc1[1]) + side * 0.5) / ds_n
                c_best = (float(v1), max(0.0, float(v1) - v2), s_cand, gx, gy)

            if c_best[0] >= 0.45:
                f_sc, f_scale, f_x, f_y, _ = _refine_scale_near(
                    c_best[3], c_best[4], c_best[2], 0.0, is_rotating=False
                )
                north_best = (f_sc, c_best[1], f_scale, f_x, f_y)
                # auto 模式下若 0° 已拿到高置信唯一峰，立即返回，免去 360° 扫描开销
                if req_mode == "auto" and f_sc >= 0.62 and c_best[1] >= 0.12:
                    heading = self._extract_world_heading(minimap_bgr, f_x, f_y, f_scale, "north_up", 0.0)
                    return GlobalMinimapMatch(
                        matched=True,
                        map_x=f_x,
                        map_y=f_y,
                        scale=f_scale,
                        mode="north_up",
                        confidence=f_sc,
                        margin=c_best[1],
                        heading_deg=heading,
                        map_rot_deg=0.0,
                    )

        # 阶段 B：360° 旋转视角全图搜索（仅 rotating 模式，或 auto 模式下 0° 未达高置信时触发）
        rot_best: tuple[float, float, float, float, float, float] | None = None  # (full_sc, margin, scale, x, y, rot)
        if req_mode == "rotating" or (req_mode == "auto" and (north_best is None or north_best[0] < 0.62)):
            ds_r = 0.16
            map_r = self._get_global_gray(ds_r)
            peaks: list[tuple[float, float, float, float, float, float]] = []  # (v1, v2_same_ang, s, ang, gx, gy)
            for s_cand in candidate_scales:
                side = max(24, int(round(mini_side * s_cand * ds_r)))
                if side >= map_r.shape[0] or side >= map_r.shape[1]:
                    continue
                base_tpl = cv2.resize(mini_gray, (side, side), interpolation=cv2.INTER_AREA)
                mask = build_annular_mask(side)
                ring_vals = base_tpl[mask > 0]
                if ring_vals.size < 32 or float(np.std(ring_vals)) < 10.0:
                    continue
                suppress_r = max(10, int(round(side * 0.8)))
                for ang in _FULL_360_COARSE_ANGLES:
                    tpl = _rotate_image(base_tpl, -ang) if abs(ang) > 0.5 else base_tpl
                    res = cv2.matchTemplate(map_r, tpl, cv2.TM_CCOEFF_NORMED, mask=mask)
                    res = np.nan_to_num(res, nan=-1.0, posinf=-1.0, neginf=-1.0)
                    _, v1, _, loc1 = cv2.minMaxLoc(res)
                    if not math.isfinite(v1):
                        continue
                    gx = (float(loc1[0]) + side * 0.5) / ds_r
                    gy = (float(loc1[1]) + side * 0.5) / ds_r
                    v2_local = _second_peak_in_map(res, loc1, suppress_r=suppress_r)
                    peaks.append((float(v1), v2_local, s_cand, float(ang), gx, gy))

            if peaks:
                peaks.sort(reverse=True)
                best_v1, best_v2_same, best_s, best_ang, best_gx, best_gy = peaks[0]
                second_v = best_v2_same
                for v1, _v2s, _s, _a, gx, gy in peaks[1:]:
                    if math.hypot(gx - best_gx, gy - best_gy) > 180.0:
                        second_v = max(second_v, v1)
                        break
                margin_r = max(0.0, best_v1 - second_v)
                if best_v1 >= 0.45:
                    f_sc, f_scale, f_x, f_y, f_ang = _refine_scale_near(
                        best_gx, best_gy, best_s, best_ang, is_rotating=True
                    )
                    rot_best = (f_sc, margin_r, f_scale, f_x, f_y, f_ang)

        # 汇总最优候选并执行严格的防误锁门控：
        # 传送落地时小地图中心旁常紧邻大面积蓝色传送锚点图标，适度放宽中置信下限至 0.50（在状态机需 2 帧一致确认）
        chosen_mode = fail_mode
        chosen_sc = 0.0
        chosen_margin = 0.0
        chosen_scale = float(scale or 1.0)
        chosen_x = 0.0
        chosen_y = 0.0
        chosen_rot = 0.0

        if req_mode == "north_up" and north_best is not None:
            chosen_sc, chosen_margin, chosen_scale, chosen_x, chosen_y = north_best
            chosen_mode = "north_up"
        elif req_mode == "rotating" and rot_best is not None:
            chosen_sc, chosen_margin, chosen_scale, chosen_x, chosen_y, chosen_rot = rot_best
            chosen_mode = "rotating"
        elif req_mode == "auto":
            n_sc = north_best[0] if north_best is not None else -1.0
            r_sc = rot_best[0] if rot_best is not None else -1.0
            if (
                rot_best is not None
                and r_sc >= 0.50
                and r_sc > n_sc + 0.06
                and _min_angle_from_north(rot_best[5]) > 10.0
            ):
                chosen_sc, chosen_margin, chosen_scale, chosen_x, chosen_y, chosen_rot = rot_best
                chosen_mode = "rotating"
            elif north_best is not None:
                chosen_sc, chosen_margin, chosen_scale, chosen_x, chosen_y = north_best
                chosen_mode = "north_up"
            elif rot_best is not None:
                chosen_sc, chosen_margin, chosen_scale, chosen_x, chosen_y, chosen_rot = rot_best
                chosen_mode = "rotating" if _min_angle_from_north(rot_best[5]) > 10.0 else "north_up"
                if chosen_mode == "north_up":
                    chosen_rot = 0.0

        accepted = chosen_sc >= 0.50 and (chosen_margin >= 0.08 or chosen_sc >= 0.68)
        if not accepted:
            return GlobalMinimapMatch(
                matched=False,
                map_x=chosen_x,
                map_y=chosen_y,
                scale=chosen_scale,
                mode=chosen_mode,
                confidence=max(0.0, chosen_sc),
                margin=chosen_margin,
                heading_deg=None,
                map_rot_deg=chosen_rot,
            )

        heading = self._extract_world_heading(
            minimap_bgr, chosen_x, chosen_y, chosen_scale, chosen_mode, chosen_rot
        )
        return GlobalMinimapMatch(
            matched=True,
            map_x=chosen_x,
            map_y=chosen_y,
            scale=chosen_scale,
            mode=chosen_mode,
            confidence=chosen_sc,
            margin=chosen_margin,
            heading_deg=heading,
            map_rot_deg=chosen_rot,
        )

    def estimate_heading(
        self,
        minimap_bgr: np.ndarray,
        map_x: float,
        map_y: float,
        scale: float,
        mode: str = "north_up",
        map_rot_deg: float = 0.0,
    ) -> float | None:
        """在不执行模板匹配的情况下轻量估算当前位置处的玩家朝向（供原地转身使用）。"""
        if minimap_bgr is None or minimap_bgr.size == 0:
            return None
        return self._extract_world_heading(minimap_bgr, map_x, map_y, scale, mode, map_rot_deg)

    def _extract_aligned_ref(
        self,
        map_x: float,
        map_y: float,
        scale: float,
        target_hw: tuple[int, int],
        map_rot_deg: float = 0.0,
    ) -> np.ndarray | None:
        th, tw = target_hw
        half_w = int(round(tw * scale * 0.5))
        half_h = int(round(th * scale * 0.5))
        if abs(map_rot_deg) <= 0.5:
            x0 = int(round(map_x)) - half_w
            y0 = int(round(map_y)) - half_h
            x1 = x0 + half_w * 2
            y1 = y0 + half_h * 2
            if x0 < 0 or y0 < 0 or x1 > MAP_WIDTH or y1 > MAP_HEIGHT or x1 <= x0 or y1 <= y0:
                return None
            crop = self._assets.bgr[y0:y1, x0:x1]
            return cv2.resize(crop, (tw, th), interpolation=cv2.INTER_AREA)

        # 旋转模式下先裁出足够大的外接正方形，旋转 +map_rot_deg（CCW）后再取中心与小地图 1:1 对齐
        pad_r = int(math.ceil(math.hypot(half_w, half_h))) + 2
        x0 = int(round(map_x)) - pad_r
        y0 = int(round(map_y)) - pad_r
        x1 = int(round(map_x)) + pad_r
        y1 = int(round(map_y)) + pad_r
        if x0 < 0 or y0 < 0 or x1 > MAP_WIDTH or y1 > MAP_HEIGHT or x1 <= x0 or y1 <= y0:
            return None
        big_crop = self._assets.bgr[y0:y1, x0:x1]
        bh, bw = big_crop.shape[:2]
        M = cv2.getRotationMatrix2D((bw * 0.5, bh * 0.5), float(map_rot_deg), 1.0)
        rot = cv2.warpAffine(big_crop, M, (bw, bh), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        cx_r, cy_r = bw // 2, bh // 2
        crop = rot[cy_r - half_h : cy_r + half_h, cx_r - half_w : cx_r + half_w]
        if crop.size == 0:
            return None
        return cv2.resize(crop, (tw, th), interpolation=cv2.INTER_AREA)
