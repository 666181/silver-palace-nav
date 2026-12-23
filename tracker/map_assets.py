from __future__ import annotations

import os
import threading
import urllib.request
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

MAP_WIDTH = 6144
MAP_HEIGHT = 4096
MAP_URL = "https://gucia-library.pages.dev/assets/map.webp"
_USER_AGENT = "SilverPalaceNav/1.0"


@dataclass
class MapAssets:
    bgr: np.ndarray
    gray: np.ndarray
    edges: np.ndarray
    bigmap_scale: float
    kp_pts: np.ndarray  # shape (N, 2) float32 in full-res map.webp pixel coordinates
    descriptors: np.ndarray  # shape (N, 128) float32 SIFT descriptors


def _imread_unicode(path: Path) -> np.ndarray | None:
    data = np.fromfile(str(path), dtype=np.uint8)
    if data.size == 0:
        return None
    return cv2.imdecode(data, cv2.IMREAD_COLOR)


def compute_edge_map(gray: np.ndarray) -> np.ndarray:
    """Compute normalized Sobel gradient magnitude uint8 map for lighting-invariant matching."""
    gx = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
    mag = cv2.magnitude(gx, gy)
    return cv2.convertScaleAbs(mag, alpha=0.5)


def ensure_map_webp(dest_path: Path, url: str = MAP_URL) -> Path:
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    if dest_path.exists():
        img = _imread_unicode(dest_path)
        if img is not None and img.shape == (MAP_HEIGHT, MAP_WIDTH, 3):
            return dest_path

    tmp = dest_path.with_suffix(".webp.tmp")
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    with urllib.request.urlopen(req, timeout=30) as resp:
        tmp.write_bytes(resp.read())
    img = _imread_unicode(tmp)
    if img is None or img.shape != (MAP_HEIGHT, MAP_WIDTH, 3):
        tmp.unlink(missing_ok=True)
        shape = None if img is None else img.shape
        raise ValueError(f"Downloaded map.webp has unexpected shape {shape}; expected {(MAP_HEIGHT, MAP_WIDTH, 3)}")
    tmp.replace(dest_path)
    return dest_path


def load_map_assets(data_dir: Path, bigmap_scale: float = 0.35) -> MapAssets:
    data_dir.mkdir(parents=True, exist_ok=True)
    map_path = ensure_map_webp(data_dir / "map.webp")
    bgr = _imread_unicode(map_path)
    if bgr is None or bgr.shape != (MAP_HEIGHT, MAP_WIDTH, 3):
        raise RuntimeError(f"Failed to decode map.webp at {map_path}")

    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    edges = compute_edge_map(gray)

    scale_tag = f"{int(round(bigmap_scale * 100)):03d}"
    cache_path = data_dir / f"map_sift_{scale_tag}.npz"
    if cache_path.exists():
        cached = np.load(cache_path)
        kp_pts = cached["kp_pts"].astype(np.float32)
        descriptors = cached["descriptors"].astype(np.float32)
    else:
        small_w = max(64, int(round(MAP_WIDTH * bigmap_scale)))
        small_h = max(64, int(round(MAP_HEIGHT * bigmap_scale)))
        small_gray = cv2.resize(gray, (small_w, small_h), interpolation=cv2.INTER_AREA)
        sift = cv2.SIFT_create(nfeatures=12000)
        kps, des = sift.detectAndCompute(small_gray, None)
        if not kps or des is None:
            raise RuntimeError("SIFT failed to extract features from map.webp")
        inv_x = MAP_WIDTH / float(small_w)
        inv_y = MAP_HEIGHT / float(small_h)
        kp_pts = np.array([[kp.pt[0] * inv_x, kp.pt[1] * inv_y] for kp in kps], dtype=np.float32)
        descriptors = des.astype(np.float32)
        tmp_npz = cache_path.with_name(f".{cache_path.stem}.{os.getpid()}.{threading.get_ident()}.tmp.npz")
        with open(tmp_npz, "wb") as fh:
            np.savez_compressed(fh, kp_pts=kp_pts, descriptors=descriptors)
        tmp_npz.replace(cache_path)

    return MapAssets(
        bgr=bgr,
        gray=gray,
        edges=edges,
        bigmap_scale=bigmap_scale,
        kp_pts=kp_pts,
        descriptors=descriptors,
    )
