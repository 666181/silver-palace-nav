import math
import cv2
import numpy as np
import pytest
from pathlib import Path
from tracker.config import AppConfig
from tracker.bigmap_matcher import BigMapMatch
from tracker.state_machine import NavStateMachine
from tracker.minimap_tracker import MinimapCalibration, MinimapTrackResult, MinimapTracker
from tracker.map_assets import load_map_assets
from tracker.auto_mark import AutoChestMarker, ChestMarker
from test_state_machine import FakeBigMap, FakeMinimap
from test_auto_mark import _make_synthetic_loot_roi

def fake_frame(i):
    return np.full((48,48,3), i*15%255,np.uint8)

def test_weak_continuous_motion_does_not_trip_ema_jump_guard():
    tracks=[MinimapTrackResult(True,3000+i*13,1000,90,.45,1.2) for i in range(1,21)]
    sm=NavStateMachine(AppConfig(minimap_scale=1.2),FakeBigMap([]),FakeMinimap(None,tracks))
    sm.force_locked_for_test(3000,1000)
    for i in range(1,21):
        p=sm.step(None,fake_frame(i),i*250)
        assert p.state=='tracking'
        assert abs(p.x-(3000+i*13))<22
        assert p.confidence>=.42

def iconless(x,y):
    return BigMapMatch(True,x,y,1.0,250,False,None,True)
def closed():
    return BigMapMatch(False,0,0,1,0,False,None,False)

def test_panned_center_never_publishes_or_calibrates_distant_false_pose():
    bm=FakeBigMap([iconless(4800,1955),iconless(4801,1956),iconless(4544,1768),closed()])
    cal=MinimapCalibration(True,1.2,'north_up',.423,4897.5,2171.5)
    sm=NavStateMachine(AppConfig(),bm,FakeMinimap(cal,[]))
    for i in range(3):
        p=sm.step(fake_frame(i),fake_frame(i),i*500)
        assert p.state=='locking'
        assert p.confidence==0
        assert (p.x,p.y)==(3072,2048)
    for i in range(3,9):
        p=sm.step(fake_frame(i) if i==3 else None,fake_frame(i),i*500)
        assert p.state=='calibrating'
        assert p.confidence==0
        assert (p.x,p.y)==(3072,2048)

def test_iconless_center_requires_two_near_consistent_mini_matches():
    bm=FakeBigMap([iconless(4460,1960),iconless(4461,1960),closed()])
    good=MinimapCalibration(True,1.2,'north_up',.57,4450,1952)
    sm=NavStateMachine(AppConfig(),bm,FakeMinimap(good,[MinimapTrackResult(True,4450,1952,0,.57,1.2)]))
    sm.step(fake_frame(0),fake_frame(0),0)
    sm.step(fake_frame(1),fake_frame(1),500)
    p=sm.step(fake_frame(2),fake_frame(2),1000)
    assert p.state=='calibrating' and p.confidence==0
    p=sm.step(None,fake_frame(3),1250)
    assert p.state=='tracking' and (p.x,p.y)==(4450,1952)

@pytest.mark.parametrize('conf',[0,.25,float('nan')])
def test_weak_current_pose_cannot_auto_mark_even_with_strong_lagged_pose(conf):
    am=AutoChestMarker(confirm_frames=1,lag_sec=1.6)
    chest=[ChestMarker('c1','test',1000,2000)]
    loot=_make_synthetic_loot_roi(True,True)
    am.process_tick(10,'tracking',1000,2000,.9,np.zeros_like(loot),1080,chest,set())
    ev=am.process_tick(11.6,'tracking',1000,2000,conf,loot,1080,chest,set())
    assert ev is not None and ev.mode=='confirm'
    assert am.get_status()['count']==0

def test_large_roi_scale_unit_preserved():
    a=load_map_assets(Path('data'))
    m=MinimapTracker(a); x,y=3800,1200
    frame=cv2.resize(a.bgr[y-135:y+135,x-135:x+135],(393,393))
    scale=270/393
    res=m.track(frame,x,y,scale)
    assert res.valid and math.hypot(res.map_x-x,res.map_y-y)<5
    assert abs(res.used_scale-scale)<.07

@pytest.mark.parametrize('second_x,should_recover',[(3035,True),(3030,False),(3150,False)])
def test_short_weak_motion_gap_requires_consistent_moving_second_observation(second_x,should_recover):
    def match(x,c=.47):
        return MinimapTrackResult(True,x,1000,90,c,1.2)
    miss=MinimapTrackResult(False,3010,1000,None,.40,1.2)
    tracks=[match(3005),match(3010),miss,miss,match(3030,.43),match(second_x,.43)]
    sm=NavStateMachine(AppConfig(minimap_scale=1.2),FakeBigMap([]),FakeMinimap(None,tracks))
    sm.force_locked_for_test(3000,1000)
    for i in range(1,6):
        p=sm.step(None,fake_frame(i),i*250)
    prev=p.x
    p=sm.step(None,fake_frame(6),1500)
    if should_recover:
        assert p.state=='tracking' and p.confidence>=.42 and p.x>prev
    else:
        assert p.x==prev and p.confidence==0

def test_iconless_candidate_stops_expensive_retries_after_eight_misses():
    bm=FakeBigMap([iconless(4800,1955),iconless(4801,1956),closed()])
    bad=MinimapCalibration(True,1.2,'north_up',.425,4897,2171)
    sm=NavStateMachine(AppConfig(),bm,FakeMinimap(bad,[]))
    sm.step(fake_frame(0),fake_frame(0),0)
    sm.step(fake_frame(1),fake_frame(1),500)
    for i in range(8):
        p=sm.step(fake_frame(2) if i==0 else None,fake_frame(i+2),1000+i*250)
    assert p.state=='idle' and p.confidence==0
    assert (p.x,p.y)==(3072,2048)

def test_eco_acquisition_uses_balanced_rate_only_while_locking():
    bm=FakeBigMap([iconless(4460,1960),closed()])
    good=MinimapCalibration(True,1.2,'north_up',.57,4450,1952)
    sm=NavStateMachine(AppConfig(track_hz=2.5),bm,FakeMinimap(good,[MinimapTrackResult(True,4450,1952,0,.57,1.2)]))
    assert sm.effective_track_hz(2.5)==2.5
    p=sm.step(fake_frame(0),fake_frame(0),0)
    assert p.state=='locking' and sm.effective_track_hz(2.5)==4.
    p=sm.step(fake_frame(1),fake_frame(1),400)
    assert p.state=='calibrating' and p.confidence==0 and sm.effective_track_hz(2.5)==4.
    p=sm.step(None,fake_frame(2),650)
    assert p.state=='tracking' and sm.effective_track_hz(2.5)==2.5
    assert sm.effective_track_hz(7.)==7.

def test_normal_zoom_provisional_can_be_verified_without_expensive_calibration():
    frame=np.full((180,180,3),42,np.uint8)
    good=MinimapTrackResult(True,4450,1952,0,.58,1.5)
    bm=FakeBigMap([iconless(4460,1960),closed()])
    class NoCal(FakeMinimap):
        def calibrate(self,*args,**kwargs):
            pytest.fail("fast path should verify using local tracking")
    sm=NavStateMachine(AppConfig(),bm,NoCal(None,[good,good]))
    sm.step(frame,frame,0)
    assert sm.step(frame,frame,400).state=='calibrating'
    assert sm.step(None,frame,650).state=='tracking'

def test_custom_zoom_provisional_falls_back_after_two_fast_attempts():
    frame=np.full((180,180,3),42,np.uint8)
    good=MinimapCalibration(True,2.4,'north_up',.61,4450,1952)
    miss=MinimapTrackResult(False,4460,1960,None,.22,1.5)
    hit=MinimapTrackResult(True,4450,1952,0,.60,2.4)
    bm=FakeBigMap([iconless(4460,1960),closed()])
    sm=NavStateMachine(AppConfig(),bm,FakeMinimap(good,[miss,miss,hit]))
    sm.step(frame,frame,0)
    for i in range(1,4):
        p=sm.step(frame if i==1 else None,frame,i*250)
        assert p.state=='calibrating' and p.confidence==0
    p=sm.step(None,frame,1000)
    assert p.state=='tracking' and sm.scale==2.4
