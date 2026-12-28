from __future__ import annotations

import json
import os
import threading
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

_CONFIG_IO_LOCK = threading.RLock()


@dataclass(frozen=True)
class RoiRect:
    x: int
    y: int
    width: int
    height: int

    def to_dict(self) -> dict[str, int]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> RoiRect:
        return cls(
            x=int(raw["x"]),
            y=int(raw["y"]),
            width=int(raw["width"]),
            height=int(raw["height"]),
        )


@dataclass
class AppConfig:
    monitor_index: int = 0  # 0 = auto-select physical primary; explicit saved indexes are preserved.
    minimap_roi: RoiRect | None = None
    minimap_scale: float | None = None
    minimap_mode: str = "north_up"
    track_hz: float = 4.0
    confidence_threshold: float = 0.42
    max_jump_px: float = 180.0
    ema_alpha: float = 0.45
    host: str = "127.0.0.1"
    port: int = 18765
    lan_token: str | None = None
    auto_mark_chests: bool = True
    language: str = "auto"
    performance_mode: str = "balanced"

    def set_performance_mode(self, mode: str) -> float:
        rates = {"eco": 2.5, "balanced": 4.0, "smooth": 7.0}
        if mode not in rates:
            raise ValueError("Unknown performance mode")
        self.performance_mode = mode
        self.track_hz = rates[mode]
        return self.track_hz


def default_minimap_roi(mon_w: int, mon_h: int) -> RoiRect:
    """Default top-left circular minimap bounding box measured from 16:9 gameplay."""
    size = max(64, int(round(mon_h * 0.182)))
    # Top-left offset scales proportionally with height so 16:9 and ultrawide stay anchored top-left.
    x = int(round(mon_h * 0.076))
    y = int(round(mon_h * 0.034))
    return clamp_roi(RoiRect(x=x, y=y, width=size, height=size), mon_w, mon_h)


def clamp_roi(roi: RoiRect, mon_w: int, mon_h: int) -> RoiRect:
    """Clamp ROI rect cleanly inside [0..mon_w, 0..mon_h]."""
    w = max(16, min(int(roi.width), mon_w))
    h = max(16, min(int(roi.height), mon_h))
    x = max(0, min(int(roi.x), mon_w - w))
    y = max(0, min(int(roi.y), mon_h - h))
    return RoiRect(x=x, y=y, width=w, height=h)


def px_to_leaflet(px: float, py: float, map_height: int = 4096) -> tuple[float, float]:
    """Convert top-down map.webp pixel (px, py) to Leaflet CRS.Simple (lat, lng)."""
    return (float(map_height) - float(py), float(px))


def load_config(path: Path) -> AppConfig:
    if not path.exists():
        return AppConfig()
    raw = json.loads(path.read_text(encoding="utf-8"))
    roi_raw = raw.get("minimap_roi")
    roi = RoiRect.from_dict(roi_raw) if isinstance(roi_raw, dict) else None
    return AppConfig(
        monitor_index=int(raw.get("monitor_index", 0)),
        minimap_roi=roi,
        minimap_scale=(
            float(raw["minimap_scale"]) if raw.get("minimap_scale") is not None else None
        ),
        minimap_mode=str(raw.get("minimap_mode", "north_up")),
        track_hz=float(raw.get("track_hz", 5.0)),
        confidence_threshold=float(raw.get("confidence_threshold", 0.42)),
        max_jump_px=float(raw.get("max_jump_px", 180.0)),
        ema_alpha=float(raw.get("ema_alpha", 0.45)),
        host=str(raw.get("host", "127.0.0.1")),
        port=int(raw.get("port", 18765)),
        lan_token=(str(raw["lan_token"]).strip() or None) if raw.get("lan_token") is not None else None,
        auto_mark_chests=bool(raw.get("auto_mark_chests", True)),
        language=str(raw.get("language", "auto")).strip() or "auto",
        performance_mode=str(raw.get("performance_mode", "balanced")) if raw.get("performance_mode") in ("eco","balanced","smooth") else "balanced",
    )


def save_config(cfg: AppConfig, path: Path) -> None:
    with _CONFIG_IO_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "monitor_index": cfg.monitor_index,
            "minimap_roi": cfg.minimap_roi.to_dict() if cfg.minimap_roi else None,
            "minimap_scale": cfg.minimap_scale,
            "minimap_mode": cfg.minimap_mode,
            "track_hz": cfg.track_hz,
            "confidence_threshold": cfg.confidence_threshold,
            "max_jump_px": cfg.max_jump_px,
            "ema_alpha": cfg.ema_alpha,
            "host": cfg.host,
            "port": cfg.port,
            "lan_token": cfg.lan_token,
            "auto_mark_chests": bool(cfg.auto_mark_chests),
            "language": cfg.language,
            "performance_mode": cfg.performance_mode,
        }
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(path)


def ensure_lan_token(cfg: AppConfig, config_path: Path | None = None) -> str:
    """Return existing persisted lan_token or generate and optionally save a fresh 16-char token."""
    from tracker.lan_utils import generate_lan_token

    if cfg.lan_token and len(cfg.lan_token) >= 12:
        return cfg.lan_token
    cfg.lan_token = generate_lan_token()
    if config_path is not None:
        save_config(cfg, config_path)
    return cfg.lan_token
