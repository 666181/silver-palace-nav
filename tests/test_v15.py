from pathlib import Path
import json
import pytest
from tracker.progress_store import ProgressStore, ProgressValidationError
from tracker.config import AppConfig, load_config, save_config

def test_backup_before_clear_and_restore_corruption(tmp_path):
    path=tmp_path/"progress.json"
    store=ProgressStore(path)
    store.set_single("A",True)
    store.apply_batch({"B":True},notes_updates={"A":"室内备注"})
    store.clear_all()
    backups=sorted((tmp_path/"progress-backups").glob("progress-*.json"))
    assert backups
    assert any(json.loads(p.read_text(encoding="utf-8")).get("A") is True and json.loads(p.read_text(encoding="utf-8")).get("B") is True for p in backups)
    path.write_text("broken",encoding="utf-8")
    recovered=ProgressStore(path)
    assert set(recovered.get_snapshot()["collected"]) == {"A","B"}
    assert recovered.get_snapshot()["notes"] == {"A":"室内备注"}
    assert list(tmp_path.glob("progress-corrupt-*.json"))

def test_corrupt_progress_without_backup_not_overwritten(tmp_path):
    path=tmp_path/"progress.json"
    path.write_text("broken",encoding="utf-8")
    with pytest.raises(ProgressValidationError):
        ProgressStore(path)
    assert path.read_text(encoding="utf-8")=="broken"

def test_performance_modes_are_bounded_and_persisted(tmp_path):
    cfg=AppConfig()
    assert cfg.set_performance_mode("eco")==2.5
    assert cfg.set_performance_mode("balanced")==4.0
    assert cfg.set_performance_mode("smooth")==7.0
    with pytest.raises(ValueError): cfg.set_performance_mode("giant")
    path=tmp_path/"config.json"
    save_config(cfg,path)
    reloaded=load_config(path)
    assert reloaded.performance_mode=="smooth"
    assert reloaded.track_hz==7.0

def test_startup_timeout_cannot_open_dead_service():
    from tracker.desktop_app import startup_failure
    assert startup_failure(True,None) is None
    assert startup_failure(False,None)
    assert startup_failure(True,"port occupied")=="port occupied"

def test_marker_revision_prevents_overwriting_newer_manual_change(tmp_path):
    store=ProgressStore(tmp_path/"progress.json")
    store.set_single("A",True)
    rev=store.marker_version("A")
    store.set_single("A",False)
    store.set_single("A",True)
    assert store.set_single_if_version("A",False,rev) is None
    assert store.get_snapshot()["collected"]==["A"]
    rev=store.marker_version("A")
    assert store.set_single_if_version("A",False,rev) is not None
    assert store.get_snapshot()["collected"]==[]

def test_failed_write_keeps_memory_and_last_disk_state(tmp_path,monkeypatch):
    path=tmp_path/"progress.json"; store=ProgressStore(path)
    store.set_single("A",True)
    before=path.read_bytes()
    def fail(*args,**kwargs):
        raise OSError("simulated read-only disk")
    monkeypatch.setattr(store,"_save_locked",fail)
    with pytest.raises(OSError):
        store.set_single("B",True)
    assert store.get_snapshot()["collected"]==["A"]
    assert path.read_bytes()==before

def test_first_run_download_is_opt_in():
    path=Path(__file__).resolve().parent.parent/"白银之城导航.bat"
    s=path.read_text(encoding="utf-8")
    assert "pip install --upgrade pip" not in s
    assert "choice /C YN" in s
    assert s.index("choice /C YN") < s.index("-m pip install -r requirements.txt")
