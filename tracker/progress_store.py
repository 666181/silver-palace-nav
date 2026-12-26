from __future__ import annotations

import json
from contextlib import contextmanager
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
        self._versions: dict[str,int] = {}
        self._generation = 0
        self._serial = 0
        self._last_backup = 0.0
        self.backup_warning = ""
        self.recovered_backup: str | None = None
        self._load()

    @property
    def path(self) -> Path:
        return self._path

    @property
    def backup_dir(self) -> Path:
        return self._path.parent / "progress-backups"

    def _read_internal(self, raw: Any) -> None:
        if not isinstance(raw, dict) or raw.get("__idScheme", POINT_ID_SCHEME) != POINT_ID_SCHEME:
            raise ProgressValidationError("Invalid progress file")
        col = raw.get("collected")
        notes = raw.get("notes", {})
        if not isinstance(col, list) or not all(isinstance(x, str) and x for x in col):
            raise ProgressValidationError("Invalid collected IDs")
        if not isinstance(notes, dict) or not all(isinstance(k, str) and isinstance(v, str) for k,v in notes.items()):
            raise ProgressValidationError("Invalid progress notes")
        self._collected = set(col)
        self._notes = dict(notes)
        ts = raw.get("updated_at", 0)
        self._updated_at = float(ts) if isinstance(ts, (int, float)) else 0.0

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            self._read_internal(json.loads(self._path.read_text(encoding="utf-8")))
            return
        except (OSError, ValueError, TypeError):
            pass
        for candidate in reversed(sorted(self.backup_dir.glob("progress-*.json"))):
            try:
                raw = json.loads(candidate.read_text(encoding="utf-8"))
                if not isinstance(raw, dict) or raw.get("__idScheme") != POINT_ID_SCHEME:
                    continue
                notes = raw.get("__notes", {})
                points = {k:v for k,v in raw.items() if k not in ("__idScheme", "__notes")}
                if not all(isinstance(v, bool) for v in points.values()):
                    continue
                if not isinstance(notes, dict) or not all(isinstance(k,str) and isinstance(v,str) for k,v in notes.items()):
                    continue
            except (OSError, ValueError, TypeError):
                continue
            # Preserve the original malformed bytes; no source is silently overwritten.
            corrupt = self._path.with_name(f"progress-corrupt-{time.time_ns()}.json")
            corrupt.write_bytes(self._path.read_bytes())
            self._collected = {k for k,v in points.items() if v}
            self._notes = dict(notes)
            self._updated_at = time.time()
            self.recovered_backup = candidate.name
            self._save_locked(checkpoint=False)
            return
        raise ProgressValidationError("Progress file damaged; original preserved. Restore a JSON backup before starting.")

    def _backup_locked(self, *, force: bool = False) -> None:
        now = time.time()
        if not force and now - self._last_backup < 300:
            return
        # A backup can be imported through the existing Gucia JSON import UI.
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        payload = self.export_gucia_json()
        dest = self.backup_dir / f"progress-{time.time_ns():020d}.json"
        tmp = dest.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":"))+"\n",encoding="utf-8")
        tmp.replace(dest)
        self._last_backup = now
        self.backup_warning = ""
        for old in sorted(self.backup_dir.glob("progress-*.json"))[:-10]:
            if old.stem.removeprefix("progress-").isdigit():
                try:
                    old.unlink()
                except OSError:
                    pass

    def _save_locked(self, *, checkpoint: bool = True) -> None:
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
        if checkpoint:
            try:
                self._backup_locked()
            except OSError as exc:
                self.backup_warning = str(exc)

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

    @contextmanager
    def _write_guard(self):
        with self._lock:
            old = (self._collected.copy(), self._notes.copy(), self._updated_at,
                   self._versions.copy(), self._generation, self._serial)
            try:
                yield
            except Exception:
                self._collected,self._notes,self._updated_at,self._versions,self._generation,self._serial = old
                raise

    def _bump_marker_locked(self, marker_id: str) -> None:
        self._serial += 1
        self._versions[marker_id] = self._serial

    def marker_version(self, marker_id: str) -> tuple[int,int]:
        with self._lock:
            return self._generation, self._versions.get(marker_id, 0)

    def set_single_if_version(self, marker_id: str, collected: bool, expected: tuple[int,int], surface_ids: set[str] | None = None) -> dict[str,Any] | None:
        with self._lock:
            if self.marker_version(marker_id) != expected:
                return None
            return self.set_single(marker_id, collected, surface_ids)

    def is_collected(self, marker_id: str) -> bool:
        with self._lock:
            return marker_id in self._collected

    def set_single(
        self,
        marker_id: str,
        collected: bool,
        surface_ids: set[str] | None = None,
    ) -> dict[str, Any]:
        mid = str(marker_id).strip()
        if not mid:
            raise ProgressValidationError("点位 ID 不能为空")
        with self._write_guard():
            self._bump_marker_locked(mid)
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
        with self._write_guard():
            for k, v in updates.items():
                mid = str(k).strip()
                if not mid:
                    continue
                self._bump_marker_locked(mid)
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
        with self._write_guard():
            self._backup_locked(force=True)
            self._generation += 1
            self._versions.clear()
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

        with self._write_guard():
            self._backup_locked(force=True)
            if mode == "replace":
                self._generation += 1
                self._versions.clear()
                self._collected = set(parsed_true)
                self._notes = dict(parsed_notes)
            else:
                for mid in parsed_true:
                    self._bump_marker_locked(mid)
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
