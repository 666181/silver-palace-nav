from __future__ import annotations

import json
import math
import os
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import cv2
import numpy as np

from tracker.auto_mark import ChestMarker
from tracker.map_assets import MAP_HEIGHT, MAP_WIDTH, _USER_AGENT

DEFAULT_BASE_URL = "https://gucia-library.pages.dev"

ASSET_PATHS: dict[str, str] = {
    "data.js": "/data.js",
    "leaflet.js": "/assets/vendor/leaflet/leaflet.js",
    "leaflet.css": "/assets/vendor/leaflet/leaflet.css",
    "map.webp": "/assets/map.webp",
}

_MARKERS_ASSIGN_RE = re.compile(r"\bmarkersData\s*=\s*\[")
# Gucia now packs records by field layout and column permutation. Recognize
# only the known decoder wrapper, then parse its literal JSON argument.
_PACKED_MARKERS_RE = re.compile(
    r"\bmarkersData\s*=\s*\(\s*\(tables\)\s*=>\s*\{\s*"
    r"const\s+points\s*=\s*\[\s*\]\s*;\s*"
    r"for\s*\(const\s*\[fields,\s*columns,\s*records\]\s+of\s+tables\)\s*\{\s*"
    r"for\s*\(const\s+row\s+of\s+records\)\s*\{\s*"
    r"const\s+point\s*=\s*\{\s*\}\s*;\s*"
    r"for\s*\(let\s+i\s*=\s*0\s*;\s*i\s*<\s*fields\.length\s*;\s*i\+\+\)"
    r"\s*point\[fields\[i\]\]\s*=\s*row\[columns\[i\]\]\s*;\s*"
    r"points\[row\[0\]\]\s*=\s*point\s*;\s*\}\s*\}\s*"
    r"return\s+points\s*;\s*\}\s*\)\s*\(\s*"
)

# Explicit whitelist of stationary / in-place explore events that award 反应釜晶体 + 声望/盎司
# right at the marker location. Moving/chase events (e.g. explore_cell 捕捉失控电胞,
# explore_cat 猫咪出逃) are intentionally excluded because players finish far from the marker.
_STATIONARY_EXPLORE_CRYSTAL_ITEMS = frozenset(
    {
        "explore_danger",     # 清理危险区域
        "explore_boss",       # 对决强敌
        "explore_crisis",     # 危机平定
        "explore_nightmare",  # 集群噩梦
        "explore_erosion",    # 侵蚀之潮
        "explore_rescue",     # 人质解救
        "explore_wallgame",   # 墙壁上的游戏
        "explore_scene",      # 重现街景
        "explore_calibrate",  # 校准故障灯具
        "explore_repair",     # 古迹修复
    }
)
_SAFE_ICON_RE = re.compile(r"^[A-Za-z0-9_.-]+\.(?:svg|png|webp)$", re.IGNORECASE)
_SAFE_SHOT_RE = re.compile(
    r"^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?\.(?:webp|png|jpg|jpeg)$", re.IGNORECASE
)
_SAFE_GUCIA_REL_RE = re.compile(
    r"^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+){0,5}$"
)


@dataclass(frozen=True)
class FetchResponse:
    status: int
    body: bytes
    etag: str | None = None


@dataclass
class AssetSyncResult:
    updated_files: list[str] = field(default_factory=list)
    checked_at: float = 0.0
    offline: bool = False
    warning: str | None = None
    all_marker_ids: set[str] = field(default_factory=set)
    surface_marker_ids: set[str] = field(default_factory=set)
    etags: dict[str, str] = field(default_factory=dict)


def _default_fetcher(url: str, if_none_match: str | None) -> FetchResponse:
    headers = {"User-Agent": _USER_AGENT}
    if if_none_match:
        headers["If-None-Match"] = if_none_match
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            etag = resp.headers.get("ETag")
            body = resp.read()
            return FetchResponse(status=int(resp.status), body=body, etag=etag)
    except urllib.error.HTTPError as exc:
        if exc.code == 304:
            etag = exc.headers.get("ETag") if exc.headers else if_none_match
            return FetchResponse(status=304, body=b"", etag=etag)
        raise


def _parse_marker_records(js_text: str) -> list[dict]:
    """Read legacy JSON or the upstream packed JSON without executing JavaScript."""
    if not js_text:
        return []
    decoder = json.JSONDecoder()
    match = _MARKERS_ASSIGN_RE.search(js_text)
    if match:
        try:
            items, _ = decoder.raw_decode(js_text, match.end() - 1)
        except (ValueError, RecursionError):
            return []
        return items if isinstance(items, list) else []
    match = _PACKED_MARKERS_RE.search(js_text)
    if not match:
        return []
    try:
        tables, end = decoder.raw_decode(js_text, match.end())
    except (ValueError, RecursionError):
        return []
    if not isinstance(tables, list) or not re.match(r"\s*\)\s*;", js_text[end:]):
        return []
    by_index: dict[int, dict] = {}
    seen_ids: set[str] = set()
    for table in tables:
        if not isinstance(table, list) or len(table) != 3:
            return []
        fields, columns, records = table
        if not all(isinstance(value, list) for value in (fields, columns, records)):
            return []
        if (not fields or any(not isinstance(f, str) for f in fields)
                or len(set(fields)) != len(fields)
                or not {"id", "categoryId", "itemId", "pos"}.issubset(fields)
                or len(columns) != len(fields)
                or any(type(c) is not int for c in columns)
                or set(columns) != set(range(1, len(fields) + 1))):
            return []
        for row in records:
            if not isinstance(row, list) or len(row) != len(fields) + 1:
                return []
            index = row[0]
            if type(index) is not int or index < 0 or index in by_index:
                return []
            point = {field: row[column] for field, column in zip(fields, columns)}
            mid = point.get("id")
            if not isinstance(mid, str) or not mid or mid in seen_ids:
                return []
            pos = point.get("pos")
            try:
                valid_pos = (isinstance(pos, list) and len(pos) == 2
                             and all(type(v) in (int, float) and math.isfinite(v) for v in pos))
            except OverflowError:
                valid_pos = False
            if not valid_pos:
                return []
            seen_ids.add(mid)
            by_index[index] = point
    if set(by_index) != set(range(len(by_index))):
        return []
    return [by_index[i] for i in range(len(by_index))]


def parse_surface_chests_from_data_js(js_text: str) -> list[ChestMarker]:
    """Extract surface chests and stationary crystal-reward explore events from Gucia data.js."""
    items = _parse_marker_records(js_text)

    chests: list[ChestMarker] = []
    for entry in items:
        if not isinstance(entry, dict):
            continue
        if entry.get("indoor") or entry.get("provisional"):
            continue
        cat_id = str(entry.get("categoryId") or "")
        item_id = str(entry.get("itemId") or entry.get("subCategory") or "").strip()
        if cat_id == "chest":
            eligible = True
        elif cat_id == "explore":
            eligible = item_id in _STATIONARY_EXPLORE_CRYSTAL_ITEMS
        else:
            eligible = False
        if not eligible:
            continue
        mid = entry.get("id")
        pos = entry.get("pos")
        if not isinstance(mid, str) or not mid or not isinstance(pos, list) or len(pos) < 2:
            continue
        try:
            lat, lng = float(pos[0]), float(pos[1])
        except (TypeError, ValueError, OverflowError):
            continue
        if not (math.isfinite(lat) and math.isfinite(lng)):
            continue
        name = str(entry.get("name") or entry.get("title") or item_id or "点位").strip()
        region = str(entry.get("region") or entry.get("area") or "").strip()
        chests.append(
            ChestMarker(
                id=mid,
                name=name or "点位",
                x=lng,
                y=float(MAP_HEIGHT) - lat,
                region=region,
                sub_category=item_id,
            )
        )
    return chests


def parse_marker_ids_from_data_js(js_text: str) -> tuple[set[str], set[str]]:
    """Extract (all_marker_ids, surface_marker_ids) from Gucia Library data.js cleanly."""
    items = _parse_marker_records(js_text)

    all_ids: set[str] = set()
    surface_ids: set[str] = set()
    for entry in items:
        if not isinstance(entry, dict):
            continue
        mid = entry.get("id")
        if not isinstance(mid, str) or not mid:
            continue
        all_ids.add(mid)
        if not entry.get("indoor") and not entry.get("provisional"):
            surface_ids.add(mid)
    return (all_ids, surface_ids)


def _validate_asset_bytes(name: str, body: bytes) -> str | None:
    """Return None if valid, or a Chinese warning message if rejected."""
    if not body:
        return f"上游资源 {name} 内容为空，已保留本地缓存"
    if name == "map.webp":
        arr = np.frombuffer(body, dtype=np.uint8)
        img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if img is None:
            return "上游底图 map.webp 解码失败，已保留当前可用缓存"
        if img.shape != (MAP_HEIGHT, MAP_WIDTH, 3):
            return (
                f"上游底图尺寸已变更为 {img.shape[1]}x{img.shape[0]}"
                f"（当前导航要求 {MAP_WIDTH}x{MAP_HEIGHT}），已保留当前可用缓存"
            )
    elif name == "data.js":
        try:
            text = body.decode("utf-8")
        except UnicodeDecodeError:
            return "上游 data.js 编码无效，已保留本地缓存"
        all_ids, _ = parse_marker_ids_from_data_js(text)
        if not all_ids:
            return "上游 data.js 未解析出有效标点，已保留本地缓存"
    return None


def _valid_cached_data(path: Path) -> bytes | None:
    try:
        body = path.read_bytes()
    except OSError:
        return None
    return body if _validate_asset_bytes("data.js", body) is None else None


class MobileAssetManager:
    """Manages local cache and ETag-based upstream sync for Gucia Library assets."""

    def __init__(
        self,
        data_dir: Path,
        base_url: str = DEFAULT_BASE_URL,
        fetcher: Callable[[str, str | None], FetchResponse] | None = None,
    ) -> None:
        self._data_dir = Path(data_dir)
        self._cache_dir = self._data_dir / "mobile_cache"
        self._gucia_dir = self._data_dir / "gucia_cache"
        self._meta_path = self._cache_dir / "meta.json"
        self._base_url = base_url.rstrip("/")
        self._fetcher = fetcher or _default_fetcher
        self._lock = threading.RLock()
        self._io_lock = threading.RLock()
        self._meta: dict[str, dict[str, object]] = self._load_meta()
        self._all_ids: set[str] = set()
        self._surface_ids: set[str] = set()
        self._surface_chests: list[ChestMarker] = []
        self._refresh_marker_index()

    @property
    def cache_dir(self) -> Path:
        return self._cache_dir

    @property
    def gucia_dir(self) -> Path:
        return self._gucia_dir

    def get_asset_path(self, name: str) -> Path:
        if name == "map.webp":
            return self._data_dir / "map.webp"
        if name == "index.html":
            return self._gucia_dir / "index.html"
        return self._cache_dir / name

    def get_etag(self, name: str) -> str | None:
        with self._lock:
            entry = self._meta.get(name)
            if isinstance(entry, dict) and isinstance(entry.get("etag"), str):
                return entry["etag"]
            return None

    def get_all_etags(self) -> dict[str, str]:
        with self._lock:
            out: dict[str, str] = {}
            for name, entry in self._meta.items():
                if isinstance(entry, dict) and isinstance(entry.get("etag"), str):
                    out[name] = entry["etag"]
            return out

    def get_marker_sets(self) -> tuple[set[str], set[str]]:
        with self._lock:
            return (set(self._all_ids), set(self._surface_ids))

    def get_surface_chests(self) -> list[ChestMarker]:
        with self._lock:
            return list(self._surface_chests)

    def _load_meta(self) -> dict[str, dict[str, object]]:
        if not self._meta_path.exists():
            return {}
        try:
            raw = json.loads(self._meta_path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except Exception:
            return {}

    def _atomic_write_bytes(self, dest: Path, body: bytes) -> None:
        with self._io_lock:
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_name(f".{dest.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            tmp.write_bytes(body)
            tmp.replace(dest)

    def _save_meta(self) -> None:
        self._atomic_write_bytes(
            self._meta_path,
            (json.dumps(self._meta, indent=2, ensure_ascii=False) + "\n").encode("utf-8"),
        )

    def _refresh_marker_index(self) -> None:
        data_js = self.get_asset_path("data.js")
        if data_js.exists():
            try:
                text = data_js.read_text(encoding="utf-8", errors="replace")
                all_ids, surface_ids = parse_marker_ids_from_data_js(text)
                if all_ids:
                    self._all_ids = all_ids
                    self._surface_ids = surface_ids
                    self._surface_chests = parse_surface_chests_from_data_js(text)
            except OSError:
                pass

    def ensure_local_cache(self, include_map_webp: bool = False) -> AssetSyncResult:
        """Download any missing cache files; skip network if all required files already exist."""
        names = ["data.js", "leaflet.js", "leaflet.css"]
        if include_map_webp:
            names.append("map.webp")
        marker_path = self.get_asset_path("data.js")
        if _valid_cached_data(marker_path) is None:
            fallback = _valid_cached_data(self._gucia_dir / "data.js")
            if fallback is not None:
                self._atomic_write_bytes(marker_path, fallback)
        missing = [
            n for n in names
            if (not self.get_asset_path(n).exists()
                or (n == "data.js" and _valid_cached_data(self.get_asset_path(n)) is None))
        ]
        if not missing:
            with self._lock:
                self._refresh_marker_index()
                return AssetSyncResult(
                    updated_files=[],
                    checked_at=time.time(),
                    offline=False,
                    warning=None,
                    all_marker_ids=set(self._all_ids),
                    surface_marker_ids=set(self._surface_ids),
                    etags=self.get_all_etags(),
                )
        return self.sync_upstream(include_map_webp=include_map_webp, only_names=missing)

    def sync_upstream(
        self,
        include_map_webp: bool = True,
        only_names: list[str] | None = None,
    ) -> AssetSyncResult:
        """Check upstream ETags with If-None-Match and atomically update changed assets."""
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        self._data_dir.mkdir(parents=True, exist_ok=True)

        if only_names is not None:
            names = [n for n in only_names if n in ASSET_PATHS]
        else:
            names = ["data.js", "leaflet.js", "leaflet.css"]
            if include_map_webp:
                names.append("map.webp")

        updated: list[str] = []
        warnings: list[str] = []
        offline = False
        now = time.time()

        for name in names:
            dest = self.get_asset_path(name)
            valid_cache = dest.exists() and (
                name != "data.js" or _valid_cached_data(dest) is not None
            )
            saved_etag = self.get_etag(name) if valid_cache else None
            url = f"{self._base_url}{ASSET_PATHS[name]}"
            try:
                resp = self._fetcher(url, saved_etag)
            except Exception:
                offline = True
                continue

            if resp.status == 304:
                if resp.etag:
                    with self._lock:
                        entry = self._meta.setdefault(name, {})
                        entry["etag"] = resp.etag
                        entry["checked_at"] = now
                continue

            if resp.status != 200:
                warnings.append(f"检查 {name} 返回异常状态码 HTTP {resp.status}")
                continue

            err = _validate_asset_bytes(name, resp.body)
            if err is not None:
                warnings.append(err)
                continue

            self._atomic_write_bytes(dest, resp.body)
            updated.append(name)

            if name == "data.js":
                # Keep gucia_cache/data.js in sync so /gucia/ serves updated data immediately
                self._atomic_write_bytes(self._gucia_dir / "data.js", resp.body)

            if name == "map.webp":
                # Invalidate cached SIFT index so next load rebuilds against updated artwork.
                with self._io_lock:
                    for npz in self._data_dir.glob("map_sift_*.npz"):
                        npz.unlink(missing_ok=True)

            with self._lock:
                self._meta[name] = {
                    "etag": resp.etag or f'"{int(now)}-{len(resp.body)}"',
                    "updated_at": now,
                    "checked_at": now,
                    "size": len(resp.body),
                }

        with self._lock:
            self._refresh_marker_index()
            if "data.js" in self._meta and isinstance(self._meta["data.js"], dict):
                self._meta["data.js"]["marker_total"] = len(self._all_ids)
                self._meta["data.js"]["surface_total"] = len(self._surface_ids)
            if updated or any(n in self._meta for n in names):
                try:
                    self._save_meta()
                except OSError:
                    pass
            return AssetSyncResult(
                updated_files=updated,
                checked_at=now,
                offline=offline,
                warning="；".join(warnings) if warnings else None,
                all_marker_ids=set(self._all_ids),
                surface_marker_ids=set(self._surface_ids),
                etags=self.get_all_etags(),
            )

    def get_or_fetch_subasset(self, kind: str, rel_path: str) -> Path | None:
        """Safely return cached icon/screenshot file, fetching once on-demand from upstream."""
        clean = rel_path.strip().lstrip("/").replace("\\", "/")
        if ".." in clean or clean.startswith("."):
            return None
        if kind == "icons":
            if not _SAFE_ICON_RE.fullmatch(clean):
                return None
            url = f"{self._base_url}/assets/icons/{clean}"
        elif kind == "screenshots":
            if not _SAFE_SHOT_RE.fullmatch(clean):
                return None
            url = f"{self._base_url}/assets/screenshots/{clean}"
        else:
            return None

        root_dir = (self._cache_dir / kind).resolve()
        dest = (root_dir / clean).resolve()
        if root_dir not in dest.parents:
            return None
        if dest.exists() and dest.stat().st_size > 0:
            return dest

        try:
            resp = self._fetcher(url, None)
        except Exception:
            return None
        if resp.status != 200 or not resp.body:
            return None
        self._atomic_write_bytes(dest, resp.body)
        return dest

    def get_or_fetch_gucia_file(self, rel_path: str, revalidate: bool = False) -> Path | None:
        """Transparently cache and serve any static file from gucia-library.pages.dev."""
        clean = rel_path.strip().lstrip("/").replace("\\", "/")
        if not clean:
            clean = "index.html"
        if ".." in clean or "\x00" in clean or clean.startswith("."):
            return None
        if not _SAFE_GUCIA_REL_RE.fullmatch(clean):
            return None

        clean_lower = clean.lower()
        # Reuse our validated CV map.webp directly (zero duplicate 4.6MB download)
        if clean_lower == "assets/map.webp":
            mp = self._data_dir / "map.webp"
            if mp.exists():
                return mp

        root_dir = self._gucia_dir.resolve()
        dest = (root_dir / clean).resolve()
        if root_dir not in dest.parents:
            return None

        meta_key = f"gucia:{clean_lower}"
        exists = dest.exists() and dest.stat().st_size > 0
        if clean_lower == "data.js":
            # A partial cache must not pass the old nonempty-file check.
            valid_body = _valid_cached_data(dest)
            exists = valid_body is not None
            if exists and _valid_cached_data(self.get_asset_path("data.js")) is None:
                self._atomic_write_bytes(self.get_asset_path("data.js"), valid_body)
                with self._lock:
                    self._refresh_marker_index()
            if not exists:
                fallback = _valid_cached_data(self.get_asset_path("data.js"))
                if fallback is not None:
                    self._atomic_write_bytes(dest, fallback)
                    with self._lock:
                        self._refresh_marker_index()
                    if not revalidate:
                        return dest
                    # The replacement body might have a different ETag.
                    exists = True
                    saved_etag = None
                else:
                    saved_etag = None
            else:
                saved_etag = self.get_etag(meta_key)
        else:
            saved_etag = self.get_etag(meta_key) if exists else None
        if exists and not revalidate:
            return dest
        url = f"{self._base_url}/" if clean_lower == "index.html" else f"{self._base_url}/{clean}"
        try:
            resp = self._fetcher(url, saved_etag)
        except Exception:
            return dest if exists else None

        if resp.status == 304 and exists:
            return dest
        if resp.status != 200 or not resp.body:
            return dest if exists else None

        if clean_lower == "data.js":
            # Reject captive-portal HTML or truncated JS before touching caches
            if _validate_asset_bytes("data.js", resp.body) is not None:
                return dest if exists else None

        self._atomic_write_bytes(dest, resp.body)
        if clean_lower == "data.js":
            self._atomic_write_bytes(self._cache_dir / "data.js", resp.body)
            with self._lock:
                self._refresh_marker_index()
        with self._lock:
            self._meta[meta_key] = {
                "etag": resp.etag or f'"{int(time.time())}-{len(resp.body)}"',
                "updated_at": time.time(),
                "size": len(resp.body),
            }
            try:
                self._save_meta()
            except OSError:
                pass
        return dest

    def refresh_gucia_site_index(self) -> list[str]:
        """Revalidate Gucia index.html and clear stale JS/CSS cache when index.html changes."""
        idx = self._gucia_dir / "index.html"
        old_bytes = idx.read_bytes() if idx.exists() else b""
        new_path = self.get_or_fetch_gucia_file("index.html", revalidate=True)
        if new_path is None or not new_path.exists():
            return []
        new_bytes = new_path.read_bytes()
        if new_bytes != old_bytes:
            # Clear top-level cached JS/CSS so updated ?v= scripts are pulled fresh on next load
            for ext in ("*.js", "*.css"):
                for f in self._gucia_dir.glob(ext):
                    if f.name != "data.js":
                        f.unlink(missing_ok=True)
            return ["index.html"]
        return []
