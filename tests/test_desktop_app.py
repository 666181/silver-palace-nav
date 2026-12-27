import json
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np

from tracker.desktop_app import DesktopController, SilverPalaceDesktopApp
from tracker.mobile_assets import AssetSyncResult
from tracker.progress_store import POINT_ID_SCHEME, ProgressStore


class FakeService:
    def __init__(self, tmp_path: Path) -> None:
        self.config_path = tmp_path / "config.json"
        self.data_dir = tmp_path
        self.progress_store = ProgressStore(tmp_path / "progress.json")
        self.asset_manager = MagicMock()
        self.asset_manager.get_marker_sets.return_value = ({"BC0901", "IN0101"}, {"BC0901"})
        self.local_map_url = "http://127.0.0.1:18765/map"
        self.debug_url = "http://127.0.0.1:18765/debug"
        self.port = 18765
        self.cfg = MagicMock(monitor_index=1)
        self.stopped = False
        self.notify_called = 0
        self.lan_enabled = False
        self.lan_ip = None

    def start_background(self, on_status=None, on_ready=None):
        if on_status:
            on_status("地图与标点已是最新（地表 1 个）")
        if on_ready:
            on_ready(True, None)

    def notify_progress_changed(self):
        self.notify_called += 1

    def enable_lan(self, ip: str):
        self.lan_enabled = True
        self.lan_ip = ip
        return self.get_lan_status()

    def disable_lan(self):
        self.lan_enabled = False
        self.lan_ip = None
        return self.get_lan_status()

    def rotate_lan(self):
        return self.get_lan_status()

    def get_lan_status(self):
        return {
            "enabled": self.lan_enabled,
            "lan_ip": self.lan_ip,
            "pair_code": "123456",
            "lan_token": "TestToken1234567",
            "pair_url": f"http://{self.lan_ip}:18765/map?token=TestToken1234567" if self.lan_enabled else "",
        }

    def refresh_assets_sync(self):
        return AssetSyncResult(
            updated_files=["data.js"],
            checked_at=1.0,
            offline=False,
            warning=None,
            all_marker_ids={"BC0901", "IN0101"},
            surface_marker_ids={"BC0901"},
            etags={"data.js": '"v2"'},
        )

    def send_command(self, action: str):
        pass

    def get_ui_snapshot(self):
        return {
            "ready": True,
            "pose": {"state": "tracking", "x": 2000.0, "y": 1500.0, "heading": 180.0, "confidence": 0.9},
            "scale": 1.48,
            "backend": "winrt",
            "clients_loopback": 1,
            "clients_lan": 1 if self.lan_enabled else 0,
            "surface_collected_count": 1,
            "surface_total": 1,
            "total_collected": 1,
            "sync_status": "地图与标点已是最新（地表 1 个）",
            "lan": self.get_lan_status(),
            "mini_bgr": np.zeros((120, 120, 3), dtype=np.uint8),
        }

    def stop(self):
        self.stopped = True


def test_desktop_controller_import_export_and_status(tmp_path: Path):
    svc = FakeService(tmp_path)
    ctrl = DesktopController(svc)

    # Import Gucia JSON
    src = tmp_path / "gucia_backup.json"
    src.write_text(
        json.dumps(
            {
                "__idScheme": POINT_ID_SCHEME,
                "BC0901": True,
                "IN0101": True,
                "__notes": {"BC0901": "屋顶"},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    msg = ctrl.import_progress_file(src, mode="merge")
    assert "导入成功" in msg
    assert svc.notify_called == 1

    # Export Gucia JSON
    dest = tmp_path / "exported.json"
    out_msg = ctrl.export_progress_file(dest)
    assert "已导出" in out_msg
    exported = json.loads(dest.read_text(encoding="utf-8"))
    assert exported["__idScheme"] == POINT_ID_SCHEME
    assert exported["BC0901"] is True
    assert exported["IN0101"] is True
    assert exported["__notes"] == {"BC0901": "屋顶"}

    # Status formatting
    assert "追踪中" in ctrl.format_pose_status({"state": "tracking", "x": 100.0, "y": 200.0})
    assert "等待" in ctrl.format_pose_status({"state": "idle", "x": 0.0, "y": 0.0})


def test_desktop_app_window_smoke_construct_and_close(tmp_path: Path):
    svc = FakeService(tmp_path)
    app = SilverPalaceDesktopApp(service=svc, auto_poll=False)
    try:
        app.root.update_idletasks()
        app.refresh_ui_once()
        app.root.update_idletasks()
    finally:
        app.close()
    assert svc.stopped is True

def test_app_browser_disables_sync_for_isolated_profile(tmp_path, monkeypatch):
    from tracker import desktop_app
    from unittest.mock import Mock
    popen = Mock()
    monkeypatch.setattr(desktop_app, "find_app_browser_executable", lambda: "msedge.exe")
    monkeypatch.setattr(desktop_app.subprocess, "Popen", popen)
    desktop_app.launch_modern_app_window("http://127.0.0.1:18765/app", tmp_path)
    cmd = popen.call_args.args[0]
    assert "--disable-sync" in cmd
    assert "--no-first-run" in cmd
    assert f"--user-data-dir={(tmp_path / 'app_window_profile').resolve()}" in cmd
