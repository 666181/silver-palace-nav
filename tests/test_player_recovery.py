import numpy as np
from tracker.bigmap_matcher import BigMapMatch
from tracker.config import AppConfig, RoiRect
from tracker.minimap_tracker import MinimapCalibration, MinimapTrackResult, MinimapTracker
from tracker.state_machine import NavStateMachine
from tracker.capture import ScreenCapturer
from tracker.map_assets import load_map_assets
from pathlib import Path
from test_state_machine import FakeBigMap, FakeMinimap
import cv2
import threading


def test_reselect_while_lost_recovers_without_restart():
    dummy = np.zeros((48, 48, 3), dtype=np.uint8)
    miss = MinimapTrackResult(False, 3000, 1000, None, 0.1, 1.2)
    cal = MinimapCalibration(True, 1.5, "north_up", 0.85, 3010, 1010)
    sm = NavStateMachine(AppConfig(minimap_scale=1.2), FakeBigMap([]), FakeMinimap(cal, [miss] * 5))
    sm.force_locked_for_test(3000, 1000)
    for i in range(5):
        sm.step(None, dummy, i * 250)
    assert sm.state == "lost"
    sm.handle_command("recalibrate_scale")
    pose = sm.step(None, dummy, 1400)
    assert pose.state == "tracking"
    assert sm.scale == 1.5
    assert pose.x == 3010


def test_reselect_during_pause_does_not_leave_scale_none_after_resume():
    frame = np.zeros((48, 48, 3), dtype=np.uint8)
    cal = MinimapCalibration(True, 1.5, "north_up", 0.85, 3010, 1010)
    sm = NavStateMachine(AppConfig(minimap_scale=1.2), FakeBigMap([]), FakeMinimap(cal, []))
    sm.force_locked_for_test(3000, 1000)
    sm.handle_command("toggle_pause")
    sm.handle_command("recalibrate_scale")
    assert sm.state == "paused"
    sm.handle_command("toggle_pause")
    assert sm.step(None, frame, 1000).state == "tracking"
    assert sm.scale == 1.5


def test_confirmed_bigmap_lock_survives_missing_minimap_on_close():
    dummy = np.zeros((48, 48, 3), dtype=np.uint8)
    big = FakeBigMap([
        BigMapMatch(True, 4000, 1600, 1.0, 55, True, (500, 300)),
        BigMapMatch(True, 4002, 1602, 1.0, 53, True, (500, 300)),
        BigMapMatch(False, 0, 0, 1.0, 0, False, None)
    ])
    mini = FakeMinimap(MinimapCalibration(True, 1.2, "north_up", 0.9, 4001, 1601), [])
    sm = NavStateMachine(AppConfig(), big, mini)
    sm.step(dummy, dummy, 1000)
    sm.step(dummy, dummy, 1500)
    pose = sm.step(dummy, None, 2000)
    assert pose.state == "calibrating"
    assert pose.x == 4001
    assert sm.step(None, dummy, 2250).state == "tracking"


def test_panned_bigmap_between_fullscreen_checks_does_not_track_minimap_overlay():
    dummy = np.zeros((48, 48, 3), dtype=np.uint8)
    big = FakeBigMap([BigMapMatch(False, 0, 0, 1.0, 45, False, None, bigmap_visible=True)])
    mini = FakeMinimap(None, [MinimapTrackResult(True, 3070, 1050, 0.0, 0.9, 1.2)])
    sm = NavStateMachine(AppConfig(minimap_scale=1.2), big, mini)
    sm.force_locked_for_test(3000, 1000)
    sm.step(dummy, dummy, 1000)
    pose = sm.step(None, dummy, 1250)
    assert (pose.x, pose.y) == (3000, 1000)
    assert len(mini.tracks) == 1


def test_winrt_does_not_reuse_same_size_old_roi_when_region_changes(monkeypatch):
    class Camera:
        def __init__(self):
            self.calls = 0

        def grab(self, region=None):
            self.calls += 1
            if self.calls == 1:
                return np.full((48, 48, 3), 10, dtype=np.uint8)
            return None

    cap = ScreenCapturer.__new__(ScreenCapturer)
    cap._cam = Camera()
    cap._cam_lock = threading.Lock()
    cap._last_roi = None
    cap._last_full = None
    cap._last_roi_region = None
    cap._mss_grab_region = lambda region: np.full((48, 48, 3), 200, dtype=np.uint8)
    monkeypatch.setattr("tracker.capture.time.sleep", lambda *_: None)
    assert cap._winrt_grab((10, 10, 58, 58), "_last_roi").mean() == 10
    assert cap._winrt_grab((20, 20, 68, 68), "_last_roi").mean() == 200


import pytest


@pytest.fixture(scope="module")
def real_map_assets():
    return load_map_assets(Path("data"))


@pytest.mark.parametrize("anchor,destination", [((3800, 1200), (3920, 1200)), ((4600, 830), (4725, 860)), ((3500, 1650), (3375, 1650))])
def test_real_map_crop_after_temporary_occlusion_recovers_local_movement(real_map_assets, anchor, destination):
    """Real map image, synthetic gameplay/occlusion: not a real game recording."""
    mini = MinimapTracker(real_map_assets)
    sm = NavStateMachine(AppConfig(minimap_scale=1.2222), FakeBigMap([]), mini)
    sm.force_locked_for_test(*anchor)
    for i in range(5):
        sm.step(None, np.zeros((180, 180, 3), dtype=np.uint8), 1000 + i * 250)
    assert sm.state == "lost"
    x, y = destination
    frame = cv2.resize(real_map_assets.bgr[y-110:y+110, x-110:x+110], (180, 180))
    first = sm.step(None, frame, 2300)
    assert first.state == "lost"
    assert (first.x, first.y) == anchor
    # Confirmation must not run every healthy tracking tick.
    assert sm.step(None, frame, 2550).state == "lost"
    pose = sm.step(None, frame, 3400)
    assert pose.state == "tracking"
    assert abs(pose.x - x) <= 3
    assert abs(pose.y - y) <= 3


def test_local_recovery_rejects_far_or_inconsistent_wide_matches():
    frame = np.zeros((180, 180, 3), dtype=np.uint8)
    miss = MinimapTrackResult(False, 3000, 1000, None, 0.1, 1.2)
    far = MinimapTrackResult(True, 3500, 1000, 0.0, 0.99, 1.2)
    near_a = MinimapTrackResult(True, 3140, 1000, 0.0, 0.95, 1.2)
    near_b = MinimapTrackResult(True, 2880, 1000, 0.0, 0.95, 1.2)
    mini = FakeMinimap(None, [miss] * 5 + [miss, far, miss, near_a, miss, near_b])
    sm = NavStateMachine(AppConfig(minimap_scale=1.2), FakeBigMap([]), mini)
    sm.force_locked_for_test(3000, 1000)
    for i in range(5):
        sm.step(None, frame, i*250)
    for t in (2000, 3200, 4400):
        pose = sm.step(None, frame, t)
        assert pose.state == "lost"
        assert (pose.x, pose.y) == (3000, 1000)


def test_wide_recovery_does_not_accept_two_low_confidence_matches():
    frame = np.zeros((180, 180, 3), dtype=np.uint8)
    miss = MinimapTrackResult(False, 3000, 1000, None, 0.1, 1.2)
    weak = MinimapTrackResult(True, 3140, 1000, 0.0, 0.70, 1.2)
    mini = FakeMinimap(None, [miss] * 5 + [miss, weak, miss, weak])
    sm = NavStateMachine(AppConfig(minimap_scale=1.2), FakeBigMap([]), mini)
    sm.force_locked_for_test(3000, 1000)
    for i in range(5):
        sm.step(None, frame, i*250)
    for t in (2000, 3200):
        pose = sm.step(None, frame, t)
        assert pose.state == "lost"
        assert (pose.x, pose.y) == (3000, 1000)
    assert mini.tracks == []


def test_far_teleport_remains_lost_until_bigmap_confirmation_then_recalibrates(real_map_assets):
    dst = (4600, 830)
    full = np.zeros((100, 100, 3), dtype=np.uint8)
    empty = np.zeros((180, 180, 3), dtype=np.uint8)
    x, y = dst
    frame = cv2.resize(real_map_assets.bgr[y-110:y+110, x-110:x+110], (180, 180))
    big = FakeBigMap([
        BigMapMatch(True, x, y, 1.0, 55, True, (500, 300)),
        BigMapMatch(True, x, y, 1.0, 55, True, (500, 300)),
        BigMapMatch(False, 0, 0, 1.0, 0, False, None)
    ])
    sm = NavStateMachine(AppConfig(minimap_scale=1.2222), big, MinimapTracker(real_map_assets))
    sm.force_locked_for_test(3800, 1200)
    for i in range(5):
        sm.step(None, empty, 1000+i*250)
    assert sm.state == "lost"
    # This test simulates a user opening and closing M, not automatic global localization.
    sm.handle_command("lock_bigmap")
    assert sm.step(full, empty, 2400).state == "locking"
    assert sm.step(full, empty, 2900).state == "locking"
    pose = sm.step(full, frame, 3400)
    assert pose.state == "tracking"
    assert abs(pose.x - x) < 4
    assert abs(pose.y - y) < 4


def test_missing_minimap_frames_do_not_leave_stale_high_confidence_pose():
    sm = NavStateMachine(AppConfig(minimap_scale=1.2), FakeBigMap([]), FakeMinimap(None, []))
    sm.force_locked_for_test(3000, 1000)
    for i in range(5):
        pose = sm.step(None, None, 1000 + i*250)
        assert pose.confidence == 0
    assert pose.state == "lost"
    assert (pose.x, pose.y) == (3000, 1000)


def test_bigmap_overlay_freezes_pose_without_confidence_then_resumes_on_close():
    frame = np.zeros((48, 48, 3), dtype=np.uint8)
    big = FakeBigMap([
        BigMapMatch(False, 0, 0, 1.0, 45, False, None, bigmap_visible=True),
        BigMapMatch(False, 0, 0, 1.0, 0, False, None, bigmap_visible=False)
    ])
    mini = FakeMinimap(None, [
        MinimapTrackResult(True, 3000, 1000, 0, 0.9, 1.2),
        MinimapTrackResult(True, 3000, 1000, 0, 0.9, 1.2)
    ])
    sm = NavStateMachine(AppConfig(minimap_scale=1.2), big, mini)
    sm.force_locked_for_test(3000, 1000)
    assert sm.step(None, frame, 1000).confidence == 0.9
    assert sm.step(frame, frame, 1250).confidence == 0
    assert sm.step(None, frame, 1500).confidence == 0
    pose = sm.step(frame, frame, 2000)
    assert pose.state == "tracking"
    assert pose.confidence == 0.9
