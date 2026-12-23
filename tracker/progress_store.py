from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

POINT_ID_SCHEME = "region-blocks-v1"


class ProgressValidationError(ValueError):
    """Raised when an imported Gucia Library JSON payload fails schema validation."""


@dataclass(frozen=True)
class ImportSummary:
    mode: str
    imported_true: int
    total_collected: int
    notes_count: int


class ProgressStore:
    """Thread-safe atomic store for marker completion progress and Gucia JSON interop."""

    def __init__(self, path: Path) -> None:
        self._path = Path(path)
        self._lock = threading.RLock()
        self._collected: set[str] = set()
        self._notes: dict[str, str] = {}
        self._updated_at: float = 0.0
        self._load()

    @property
    def path(self) -> Path:
        return self._path

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(raw, dict):
            return
        col = raw.get("collected")
        if isinstance(col, list):
            self._collected = {str(x) for x in col if isinstance(x, str) and x}
        notes = raw.get("notes")
        if isinstance(notes, dict):
            self._notes = {
                str(k): str(v)
                for k, v in notes.items()
                if isinstance(k, str) and k and isinstance(v, str) and v
            }
        ts = raw.get("updated_at")
        if isinstance(ts, (int, float)):
            self._updated_at = float(ts)

    def _save_locked(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "__idScheme": POINT_ID_SCHEME,
            "collected": sorted(self._collected),
            "notes": dict(sorted(self._notes.items())),
            "updated_at": self._updated_at,
        }
        tmp = self._path.with_name(self._path.name + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(self._path)

    def get_snapshot(self, surface_ids: set[str] | None = None) -> dict[str, Any]:
        with self._lock:
            collected_list = sorted(self._collected)
            if surface_ids is not None:
                surf_col = sum(1 for mid in self._collected if mid in surface_ids)
                surf_tot = len(surface_ids)
            else:
                surf_col = len(self._collected)
                surf_tot = len(self._collected)
            return {
                "collected": collected_list,
                "notes": dict(self._notes),
                "surface_collected_count": surf_col,
                "surface_total": surf_tot,
                "total_collected": len(self._collected),
                "updated_at": self._updated_at,
                "initialized": bool(self._updated_at > 0 or self._path.exists()),
            }

    def set_single(
        self,
        marker_id: str,
        collected: bool,
        surface_ids: set[str] | None = None,
    ) -> dict[str, Any]:
        mid = str(marker_id).strip()
        if not mid:
            raise ProgressValidationError("点位 ID 不能为空")
        with self._lock:
            if collected:
                self._collected.add(mid)
            else:
                self._collected.discard(mid)
            self._updated_at = time.time()
            self._save_locked()
            return self.get_snapshot(surface_ids=surface_ids)

    def apply_batch(
        self,
        updates: dict[str, bool],
        surface_ids: set[str] | None = None,
        notes_updates: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(updates, dict):
            raise ProgressValidationError("批量更新数据格式错误")
        if notes_updates is not None and not isinstance(notes_updates, dict):
            raise ProgressValidationError("备注更新数据格式错误")
        with self._lock:
            for k, v in updates.items():
                mid = str(k).strip()
                if not mid:
                    continue
                if bool(v):
                    self._collected.add(mid)
                else:
                    self._collected.discard(mid)
            if notes_updates:
                for nk, nv in notes_updates.items():
                    mid = str(nk).strip()
                    if not mid or not isinstance(nv, str):
                        continue
                    if nv.strip():
                        self._notes[mid] = nv
                    else:
                        self._notes.pop(mid, None)
            self._updated_at = time.time()
            self._save_locked()
            return self.get_snapshot(surface_ids=surface_ids)

    def clear_all(self, surface_ids: set[str] | None = None) -> dict[str, Any]:
        with self._lock:
            self._collected.clear()
            self._notes.clear()
            self._updated_at = time.time()
            self._save_locked()
            return self.get_snapshot(surface_ids=surface_ids)

    def export_gucia_json(self, all_known_ids: set[str] | None = None) -> dict[str, Any]:
        """Export a 100% Gucia Library-compatible region-blocks-v1 JSON dictionary."""
        with self._lock:
            out: dict[str, Any] = {"__idScheme": POINT_ID_SCHEME}
            id_union: set[str] = set(self._collected)
            if all_known_ids:
                id_union.update(all_known_ids)
            for mid in sorted(id_union):
                out[mid] = mid in self._collected
            if self._notes:
                out["__notes"] = dict(sorted(self._notes.items()))
            return out

    def import_gucia_json(self, raw: Any, mode: str = "merge") -> ImportSummary:
        """Validate and import a Gucia Library progress JSON file (merge or replace)."""
        if mode not in ("merge", "replace"):
            raise ProgressValidationError(f"不支持的导入模式：{mode}")
        if not isinstance(raw, dict):
            raise ProgressValidationError("进度文件顶层必须是 JSON 对象")
        scheme = raw.get("__idScheme")
        if scheme != POINT_ID_SCHEME:
            raise ProgressValidationError(
                f"点位编号协议不匹配（需要 {POINT_ID_SCHEME}，实际为 {scheme!r}）"
            )

        parsed_true: set[str] = set()
        for key, value in raw.items():
            if key in ("__idScheme", "__notes"):
                continue
            if not isinstance(key, str) or not key.strip():
                raise ProgressValidationError("存在非法的点位 ID")
            if not isinstance(value, bool):
                raise ProgressValidationError(f"点位 {key} 的收集状态必须是布尔值")
            if value:
                parsed_true.add(key.strip())

        parsed_notes: dict[str, str] = {}
        if "__notes" in raw:
            raw_notes = raw["__notes"]
            if not isinstance(raw_notes, dict):
                raise ProgressValidationError("__notes 字段必须是对象")
            for nk, nv in raw_notes.items():
                if not isinstance(nk, str) or not nk.strip() or not isinstance(nv, str):
                    raise ProgressValidationError(f"点位备注 {nk!r} 格式非法")
                if nv.strip():
                    parsed_notes[nk.strip()] = nv

        with self._lock:
            if mode == "replace":
                self._collected = set(parsed_true)
                self._notes = dict(parsed_notes)
            else:
                self._collected.update(parsed_true)
                for nk, nv in parsed_notes.items():
                    self._notes[nk] = nv
            self._updated_at = time.time()
            self._save_locked()
            return ImportSummary(
                mode=mode,
                imported_true=len(parsed_true),
                total_collected=len(self._collected),
                notes_count=len(self._notes),
            )
