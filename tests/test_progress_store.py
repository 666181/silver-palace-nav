from pathlib import Path
import pytest

from tracker.progress_store import (
    POINT_ID_SCHEME,
    ProgressStore,
    ProgressValidationError,
)


def test_single_batch_clear_and_atomic_reload(tmp_path: Path):
    p = tmp_path / "progress.json"
    store = ProgressStore(p)

    snap0 = store.get_snapshot(surface_ids={"A1", "A2", "A3"})
    assert snap0["collected"] == []
    assert snap0["surface_collected_count"] == 0
    assert snap0["surface_total"] == 3

    store.set_single("A1", True)
    store.apply_batch({"A2": True, "A3": False})
    reloaded = ProgressStore(p)
    snap1 = reloaded.get_snapshot(surface_ids={"A1", "A2", "A3"})
    assert set(snap1["collected"]) == {"A1", "A2"}
    assert snap1["surface_collected_count"] == 2

    reloaded.clear_all()
    cleared_snap = ProgressStore(p).get_snapshot()
    assert cleared_snap["collected"] == []
    assert cleared_snap["initialized"] is True

    # Brand new never-written store reports initialized=False
    fresh = ProgressStore(tmp_path / "fresh.json").get_snapshot()
    assert fresh["initialized"] is False

    # Batch notes updates + removal via empty string
    store.apply_batch({"A1": True}, notes_updates={"A1": "屋顶密码 1234"})
    assert store.get_snapshot()["notes"] == {"A1": "屋顶密码 1234"}
    store.apply_batch({}, notes_updates={"A1": ""})
    assert store.get_snapshot()["notes"] == {}


def test_lossless_indoor_ids_and_notes_roundtrip_with_surface_counter(tmp_path: Path):
    store = ProgressStore(tmp_path / "progress.json")
    incoming = {
        "__idScheme": POINT_ID_SCHEME,
        "BC0901": True,
        "SF0208": False,
        "IN0101": True,  # indoor/sewer point
        "__notes": {
            "BC0901": "屋顶",
            "IN0101": "下水道角落",
        },
    }
    summary = store.import_gucia_json(incoming, mode="replace")
    assert summary.imported_true == 2
    assert summary.total_collected == 2
    assert summary.notes_count == 2

    # Surface counter only counts surface IDs, not indoor IDs
    surface_ids = {"BC0901", "SF0208"}
    snap = store.get_snapshot(surface_ids=surface_ids)
    assert snap["surface_collected_count"] == 1
    assert snap["surface_total"] == 2
    assert set(snap["collected"]) == {"BC0901", "IN0101"}
    assert snap["notes"] == {"BC0901": "屋顶", "IN0101": "下水道角落"}

    # Toggle a surface marker, then export back to Gucia format -> indoor ID & notes stay intact!
    store.set_single("SF0208", True)
    exported = store.export_gucia_json(all_known_ids={"BC0901", "SF0208", "IN0101", "NEW01"})
    assert exported["__idScheme"] == POINT_ID_SCHEME
    assert exported["BC0901"] is True
    assert exported["SF0208"] is True
    assert exported["IN0101"] is True
    assert exported["NEW01"] is False
    assert exported["__notes"] == {"BC0901": "屋顶", "IN0101": "下水道角落"}


def test_import_merge_vs_replace(tmp_path: Path):
    store = ProgressStore(tmp_path / "progress.json")
    store.apply_batch({"M1": True, "M2": True})

    # Merge keeps M1=True even though import has M1=False
    store.import_gucia_json(
        {
            "__idScheme": POINT_ID_SCHEME,
            "M1": False,
            "M3": True,
            "__notes": {"M3": "密码 1234"},
        },
        mode="merge",
    )
    snap_m = store.get_snapshot()
    assert set(snap_m["collected"]) == {"M1", "M2", "M3"}
    assert snap_m["notes"] == {"M3": "密码 1234"}

    # Replace overwrites completely
    store.import_gucia_json(
        {
            "__idScheme": POINT_ID_SCHEME,
            "M1": False,
            "M4": True,
        },
        mode="replace",
    )
    snap_r = store.get_snapshot()
    assert set(snap_r["collected"]) == {"M4"}
    assert snap_r["notes"] == {}


def test_export_offline_fallback_without_known_ids(tmp_path: Path):
    store = ProgressStore(tmp_path / "progress.json")
    store.set_single("BC0901", True)
    exported = store.export_gucia_json(None)
    assert exported == {"__idScheme": POINT_ID_SCHEME, "BC0901": True}


def test_import_rejects_invalid_scheme_or_types(tmp_path: Path):
    store = ProgressStore(tmp_path / "progress.json")
    store.set_single("KEEP1", True)

    with pytest.raises(ProgressValidationError):
        store.import_gucia_json({"__idScheme": "wrong-v0", "A": True}, mode="replace")

    with pytest.raises(ProgressValidationError):
        store.import_gucia_json({"__idScheme": POINT_ID_SCHEME, "A": "yes"}, mode="replace")

    with pytest.raises(ProgressValidationError):
        store.import_gucia_json(
            {"__idScheme": POINT_ID_SCHEME, "A": True, "__notes": {"A": 123}},
            mode="replace",
        )

    # Store must remain untouched after rejected imports
    assert store.get_snapshot()["collected"] == ["KEEP1"]
