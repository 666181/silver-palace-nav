import numpy as np
from tracker.bigmap_matcher import BigMapMatch
from tracker.config import AppConfig
from tracker.minimap_tracker import MinimapCalibration, MinimapTrackResult
from tracker.state_machine import NavStateMachine


class FakeBigMap:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def match_frame(self, frame, allow_center_fallback=True):
        self.calls.append(allow_center_fallback)
        if self.responses:
            return self.responses.pop(0)
        return BigMapMatch(False, 0.0, 0.0, 1.0, 0, False, None)


class FakeMinimap:
    def __init__(self, cal, tracks):
        self.cal = cal
        self.tracks = list(tracks)

    def calibrate(self, img, ax, ay):
        return self.cal

    def track(self, img, px, py, scale, mode="north_up", prev_heading=None, search_radius=260):
        if self.tracks:
            return self.tracks.pop(0)
        return MinimapTrackResult(False, px, py, prev_heading, 0.1, scale)


def test_bigmap_two_frame_lock_then_calibrate_then_track():
    dummy = np.zeros((20, 20, 3), dtype=np.uint8)
    big = FakeBigMap(
        [
            BigMapMatch(True, 3000.0, 1000.0, 1.0, 50, True, (500.0, 300.0)),
            BigMapMatch(True, 3004.0, 1002.0, 1.0, 52, True, (500.0, 300.0)),
            BigMapMatch(False, 0.0, 0.0, 1.0, 0, False, None),  # big map closed
        ]
    )
    mini = FakeMinimap(
        MinimapCalibration(True, 1.2, "north_up", 0.85, 3003.0, 1001.0),
        [MinimapTrackResult(True, 3023.0, 1011.0, 180.0, 0.88, 1.2)],
    )
    sm = NavStateMachine(AppConfig(), big, mini)
    assert sm.step(dummy, dummy, 1000).state == "locking"
    assert sm.step(dummy, dummy, 1200).state == "locking"  # confirmed, waiting for close
    assert sm.step(dummy, dummy, 1400).state == "tracking"  # closed -> calibrated -> tracking
    pose = sm.step(None, dummy, 1600)
    assert pose.state == "tracking"
    assert pose.x > 3003.0
    assert pose.lat == 4096.0 - pose.y


def test_panned_bigmap_without_player_icon_does_not_overwrite_tracking():
    dummy = np.zeros((20, 20, 3), dtype=np.uint8)
    big = FakeBigMap([BigMapMatch(False, 0.0, 0.0, 1.0, 0, False, None)])
    mini = FakeMinimap(None, [MinimapTrackResult(True, 3010.0, 1005.0, 90.0, 0.8, 1.2)])
    sm = NavStateMachine(AppConfig(minimap_scale=1.2), big, mini)
    sm.force_locked_for_test(3000.0, 1000.0)
    pose = sm.step(dummy, dummy, 5000)
    assert big.calls == [False]
    assert pose.state == "tracking"
    assert abs(pose.x - 3004.5) < 1.0


def test_first_tracking_heading_snaps_without_averaging_zero():
    dummy = np.zeros((20, 20, 3), dtype=np.uint8)
    big = FakeBigMap(
        [
            BigMapMatch(True, 3000.0, 1000.0, 1.0, 50, True, (500.0, 300.0)),
            BigMapMatch(True, 3002.0, 1001.0, 1.0, 52, True, (500.0, 300.0)),
            BigMapMatch(False, 0.0, 0.0, 1.0, 0, False, None),
        ]
    )
    mini = FakeMinimap(
        MinimapCalibration(True, 1.2, "north_up", 0.85, 3001.0, 1000.0, heading_deg=180.0),
        [MinimapTrackResult(True, 3010.0, 1005.0, 182.0, 0.88, 1.2)],
    )
    sm = NavStateMachine(AppConfig(), big, mini)
    sm.step(dummy, dummy, 1000)
    sm.step(dummy, dummy, 1200)
    first_track = sm.step(dummy, dummy, 1400)
    assert first_track.state == "tracking"
    assert abs(first_track.heading - 180.0) < 1.0
    second_track = sm.step(None, dummy, 1600)
    assert 178.0 <= second_track.heading <= 184.0


def test_occlusion_enters_lost_and_rejects_jump():
    dummy = np.zeros((20, 20, 3), dtype=np.uint8)
    tracks = [
        MinimapTrackResult(True, 3500.0, 1000.0, 90.0, 0.85, 1.2),  # impossible +500px jump -> rejected
        *[MinimapTrackResult(False, 3000.0, 1000.0, None, 0.12, 1.2) for _ in range(5)],
    ]
    sm = NavStateMachine(AppConfig(minimap_scale=1.2), FakeBigMap([]), FakeMinimap(None, tracks))
    sm.force_locked_for_test(3000.0, 1000.0)
    p1 = sm.step(None, dummy, 1000)
    assert p1.x == 3000.0
    assert p1.state == "tracking"
    p = p1
    for i in range(5):
        p = sm.step(None, dummy, 1200 + i * 200)
    assert p.state == "lost"
    assert p.x == 3000.0


def test_panned_bigmap_over_many_frames_never_degrades_to_lost_or_overwrites():
    dummy = np.zeros((20, 20, 3), dtype=np.uint8)
    # Big map is open and panned away (bigmap_visible=True, player_icon_found=False -> matched=False)
    big = FakeBigMap(
        [BigMapMatch(False, 0.0, 0.0, 1.0, 45, False, None, bigmap_visible=True) for _ in range(10)]
    )
    # Minimap sees big-map HUD top-left so track() returns invalid
    mini = FakeMinimap(None, [MinimapTrackResult(False, 3000.0, 1000.0, None, 0.05, 1.2) for _ in range(10)])
    sm = NavStateMachine(AppConfig(minimap_scale=1.2), big, mini)
    sm.force_locked_for_test(4600.0, 830.0, heading=180.0)
    for i in range(10):
        pose = sm.step(dummy, dummy, 1000 + i * 200)
        assert pose.state == "tracking"
        assert pose.x == 4600.0 and pose.y == 830.0
    assert all(call is False for call in big.calls)


def test_repeated_jump_rejections_enter_lost_after_five_misses():
    dummy = np.zeros((20, 20, 3), dtype=np.uint8)
    tracks = [MinimapTrackResult(True, 3600.0, 1000.0, 90.0, 0.85, 1.2) for _ in range(5)]
    sm = NavStateMachine(AppConfig(minimap_scale=1.2), FakeBigMap([]), FakeMinimap(None, tracks))
    sm.force_locked_for_test(3000.0, 1000.0)
    pose = None
    for i in range(5):
        pose = sm.step(None, dummy, 1000 + i * 200)
    assert pose is not None
    assert pose.state == "lost"
    assert pose.x == 3000.0


def test_pause_from_idle_resumes_to_idle_and_brief_glance_preserves_tracking():
    dummy = np.zeros((20, 20, 3), dtype=np.uint8)
    sm_idle = NavStateMachine(AppConfig(minimap_scale=1.2), FakeBigMap([]), FakeMinimap(None, []))
    sm_idle.handle_command("toggle_pause")
    assert sm_idle.state == "paused"
    sm_idle.handle_command("toggle_pause")
    assert sm_idle.state == "idle"

    # Brief 1-frame big-map glance during tracking then closed should NOT overwrite pose or drop to idle.
    big = FakeBigMap(
        [
            BigMapMatch(True, 1500.0, 1500.0, 1.0, 50, True, (500.0, 300.0), bigmap_visible=True),
            BigMapMatch(False, 0.0, 0.0, 1.0, 0, False, None, bigmap_visible=False),
        ]
    )
    mini = FakeMinimap(None, [MinimapTrackResult(True, 4605.0, 832.0, 180.0, 0.85, 1.2)])
    sm = NavStateMachine(AppConfig(minimap_scale=1.2), big, mini)
    sm.force_locked_for_test(4600.0, 830.0)
    p1 = sm.step(dummy, dummy, 1000)
    assert p1.x == 4600.0 and p1.y == 830.0
    p2 = sm.step(dummy, dummy, 1200)
    assert p2.state == "tracking"
    assert abs(p2.x - 4600.0) < 20.0


def test_healthy_tracking_skips_bigmap_poll_until_minimap_misses_and_skips_stationary_frames():
    class CountingMini:
        def __init__(self):
            self.track_calls = 0

        def calibrate(self, *a, **kw):
            return None

        def track(self, img, px, py, scale, **kw):
            self.track_calls += 1
            return MinimapTrackResult(True, px, py, 180.0, 0.85, scale)

    mini = CountingMini()
    sm = NavStateMachine(AppConfig(minimap_scale=1.2), FakeBigMap([]), mini)
    sm.force_locked_for_test(3000.0, 1000.0, heading=180.0)

    # Healthy tracking should NOT need full-screen big-map grabs.
    assert sm.wants_bigmap_frame(elapsed_since_last_big=5.0) is False

    # Stationary minimap frame repeated 4 times should only invoke track() once.
    frame = np.full((60, 60, 3), 120, dtype=np.uint8)
    sm.step(None, frame, 1000)
    sm.step(None, frame, 1250)
    sm.step(None, frame, 1500)
    sm.step(None, frame, 1750)
    assert mini.track_calls == 1

    # Once a minimap miss occurs (e.g. user pressed M to open big map), big-map check triggers immediately.
    miss_mini = FakeMinimap(None, [MinimapTrackResult(False, 3000.0, 1000.0, None, 0.1, 1.2)])
    sm2 = NavStateMachine(AppConfig(minimap_scale=1.2), FakeBigMap([]), miss_mini)
    sm2.force_locked_for_test(3000.0, 1000.0)
    sm2.step(None, frame, 1000)
    assert sm2.wants_bigmap_frame(elapsed_since_last_big=0.5) is True
