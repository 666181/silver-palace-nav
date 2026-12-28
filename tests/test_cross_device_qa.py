import asyncio
import sys
from types import SimpleNamespace
from pathlib import Path
import cv2
import numpy as np
import pytest
from aiohttp.test_utils import TestClient, TestServer
from tracker.capture import ScreenCapturer
from tracker.config import AppConfig, RoiRect
from tracker.map_assets import load_map_assets
from tracker.minimap_tracker import MinimapTracker
from tracker.server import create_app
from tracker.state_machine import NavStateMachine
from test_server_ws import DummyBig, DummyMini

class FakeCamera:
    def __init__(self, size=(3840,2160), error=False):
        self.size=size
        self.error=error
        self.released=False
    def grab(self, region=None):
        if self.error:
            raise RuntimeError("device removed")
        w,h=self.size if region is None else (region[2]-region[0],region[3]-region[1])
        return np.zeros((h,w,3),dtype=np.uint8)
    def release(self):
        self.released=True

def mock_monitors(monkeypatch,monitors,info,make):
    sct=SimpleNamespace(monitors=[{}]+monitors)
    monkeypatch.setattr(ScreenCapturer,"_get_sct",lambda self:sct)
    monkeypatch.setitem(sys.modules,"dxcam",SimpleNamespace(output_info=lambda:info,create=make))

@pytest.mark.parametrize("idx,expected",[(1,(1,0)),(2,(0,0))])
def test_select_reordered_multi_adapter_outputs(monkeypatch,idx,expected):
    dims={(0,0):(3840,2160),(1,0):(1400,2240)}
    calls=[]
    def make(device_idx=0,output_idx=None,**kwargs):
        calls.append((device_idx,output_idx))
        return FakeCamera(dims[(device_idx,output_idx)])
    monitors=[{"left":-1400,"top":0,"width":1400,"height":2240,"is_primary":False},
              {"left":0,"top":0,"width":3840,"height":2160,"is_primary":True}]
    mock_monitors(monkeypatch,monitors,
                  "Device[0] Output[0]: Res:(3840, 2160) Rot:0 Primary:True\nDevice[1] Output[0]: Res:(1400, 2240) Rot:270 Primary:False",make)
    c=ScreenCapturer(idx)
    try:
        assert calls==[expected]
        assert c.backend_name=="winrt"
        f=c.grab_full()
        assert f.shape[:2]==(monitors[idx-1]["height"],monitors[idx-1]["width"])
    finally: c.close()

def test_ambiguous_same_resolution_secondary_outputs_use_safe_mss(monkeypatch):
    calls=[]
    monitors=[{"left":0,"top":0,"width":1920,"height":1080,"is_primary":True},
              {"left":1920,"top":0,"width":1920,"height":1080,"is_primary":False},
              {"left":-1920,"top":0,"width":1920,"height":1080,"is_primary":False}]
    mock_monitors(monkeypatch,monitors,
        "\n".join(["Device[0] Output[0]: Res:(1920, 1080) Rot:0 Primary:True",
                   "Device[0] Output[1]: Res:(1920, 1080) Rot:0 Primary:False",
                   "Device[1] Output[0]: Res:(1920, 1080) Rot:0 Primary:False"]),
        lambda **kw: (calls.append(kw),FakeCamera((1920,1080)))[1])
    c=ScreenCapturer(2)
    try:
        assert c.backend_name=="mss"
        assert not calls
    finally:c.close()

def test_winrt_runtime_error_uses_mss_and_releases_failed_camera(monkeypatch):
    bad=FakeCamera((1920,1080),error=True)
    mock_monitors(monkeypatch,[{"left":0,"top":0,"width":1920,"height":1080}],
          "Device[0] Output[0]: Res:(1920, 1080) Rot:0 Primary:True",lambda **kw:bad)
    monkeypatch.setattr(ScreenCapturer,"_mss_grab_region",lambda self,region:np.full((48,48,3),3,dtype=np.uint8))
    c=ScreenCapturer(1)
    try:
        a=c.grab_roi(RoiRect(10,10,48,48))
        assert a.mean()==3
        assert c.backend_name=="mss"
        assert bad.released
    finally:c.close()

def test_wrong_full_frame_dimensions_rejected_and_fallback(monkeypatch):
    bad=FakeCamera((3840,2160))
    mock_monitors(monkeypatch,[{"left":0,"top":0,"width":1920,"height":1080}],
          "Device[0] Output[0]: Res:(1920, 1080) Rot:0 Primary:True",lambda **kw:bad)
    monkeypatch.setattr(ScreenCapturer,"_mss_grab_region",lambda self,region:np.zeros((1080,1920,3),dtype=np.uint8))
    c=ScreenCapturer(1)
    try:
        assert c.grab_full().shape==(1080,1920,3)
        assert c.backend_name=="mss"
        assert bad.released
    finally:c.close()

@pytest.mark.asyncio
async def test_continuous_capture_error_invalidates_pose_and_preview():
    calls=0
    def provider(need_big):
        nonlocal calls
        calls+=1
        raise RuntimeError("display temporarily unavailable")
    cfg=AppConfig(minimap_scale=1.2,track_hz=15)
    sm=NavStateMachine(cfg,DummyBig(),DummyMini())
    sm.force_locked_for_test(3200,1400)
    app=create_app(sm,config=cfg,frame_provider=provider)
    async with TestClient(TestServer(app)) as c:
        await asyncio.sleep(1.15)
        data=await (await c.get("/api/state")).json()
        assert calls>=5
        assert data["state"]=="lost"
        assert data["confidence"]==0

@pytest.fixture(scope="module")
def map_assets():
    return load_map_assets(Path("data"))

@pytest.mark.parametrize("roi,world_patch",[(128,360),(180,400),(256,440),(392,560)])
def test_large_map_templates_do_not_exceed_tracking_window(map_assets,roi,world_patch):
    tracker=MinimapTracker(map_assets)
    x,y=3800,1200
    shift_x,shift_y=20,-15
    h=world_patch//2
    crop=map_assets.bgr[y+shift_y-h:y+shift_y+h,x+shift_x-h:x+shift_x+h]
    frame=cv2.resize(crop,(roi,roi))
    result=tracker.track(frame,x,y,world_patch/roi)
    assert result.valid
    assert abs(result.map_x-(x+shift_x))<=4
    assert abs(result.map_y-(y+shift_y))<=4


@pytest.mark.parametrize("roi,world_patch",[(128,400),(180,560),(450,204),(392,220),(180,220),(256,220)])
def test_calibrate_scale_over_resolution_and_zoom_range(map_assets,roi,world_patch):
    t=MinimapTracker(map_assets)
    x,y=3800,1200;h=world_patch//2
    image=cv2.resize(map_assets.bgr[y-h:y+h,x-h:x+h],(roi,roi))
    res=t.calibrate(image,x+8,y-5)
    assert res.success
    assert abs(res.scale-world_patch/roi)<=0.06
    assert abs(res.map_x-x)<=4
    assert abs(res.map_y-y)<=4


def test_gradual_minimap_zoom_does_not_leave_tracker_stuck_at_old_scale(map_assets):
    from tracker.state_machine import NavStateMachine
    tracker=MinimapTracker(map_assets)
    sm=NavStateMachine(AppConfig(minimap_scale=220/180),DummyBig(),tracker)
    sm.force_locked_for_test(3800,1200)
    for i,patch in enumerate([220,234,234,248,248,262,262,276,276,290,290,290,290,290]):
        h=patch//2
        im=cv2.resize(map_assets.bgr[1200-h:1200+h,3800-h:3800+h],(180,180))
        pose=sm.step(None,im,1000+250*i)
    assert pose.state=="tracking"
    assert abs(pose.x-3800)+abs(pose.y-1200)<=5
    assert abs(sm.scale-290/180)<0.15


def test_black_minimap_calibration_does_not_run_expensive_scale_search(map_assets,monkeypatch):
    def no_match(*args,**kw):
        pytest.fail("uniform loading screen should be rejected before multiscale matching")
    monkeypatch.setattr("tracker.minimap_tracker._match_masked_patch",no_match)
    r=MinimapTracker(map_assets).calibrate(np.zeros((392,392,3),dtype=np.uint8),3800,1200)
    assert not r.success


def test_auto_monitor_index_uses_actual_primary(monkeypatch):
    monitors=[{"left":-1400,"top":0,"width":1400,"height":2240,"is_primary":False},
              {"left":0,"top":0,"width":3840,"height":2160,"is_primary":True}]
    mock_monitors(monkeypatch,monitors,
                  "Device[0] Output[0]: Res:(3840, 2160) Rot:0 Primary:True\nDevice[1] Output[0]: Res:(1400, 2240) Rot:270 Primary:False",
                  lambda **kw:FakeCamera((3840,2160)))
    assert AppConfig().monitor_index==0
    c=ScreenCapturer(0)
    try:
        assert c.monitor_index==2
        assert c.monitor_size()==(3840,2160)
    finally:c.close()


def test_old_roi_in_flight_cannot_calibrate_new_region():
    from test_state_machine import FakeBigMap,FakeMinimap
    from tracker.minimap_tracker import MinimapCalibration
    frame=np.zeros((180,180,3),dtype=np.uint8)
    mini=FakeMinimap(MinimapCalibration(True,1.5,"north_up",.9,3010,1010),[])
    sm=NavStateMachine(AppConfig(minimap_scale=1.2),FakeBigMap([]),mini)
    sm.force_locked_for_test(3000,1000)
    prior=getattr(sm,"capture_generation",None)
    sm.handle_command("recalibrate_scale")
    if prior is None:
        pose=sm.step(None,frame,1000)
    else:
        pose=sm.step(None,frame,1000,prior)
    assert pose.state=="calibrating"
    assert sm.scale is None
    pose=sm.step(None,frame,1250,getattr(sm,"capture_generation"))
    assert pose.state=="tracking"
    assert sm.scale==1.5


@pytest.mark.parametrize("anchor,distant",[((2577,379),(3345,322)),((5067,2831),(1298,2073))])
def test_distant_low_score_false_match_after_loss_does_not_relock(map_assets,anchor,distant):
    from test_state_machine import FakeBigMap
    tracker=MinimapTracker(map_assets)
    sm=NavStateMachine(AppConfig(minimap_scale=220/180),FakeBigMap([]),tracker)
    sm.force_locked_for_test(*anchor)
    for i in range(5):
        sm.step(None,np.zeros((180,180,3),dtype=np.uint8),1000+i*250)
    assert sm.state=="lost"
    bx,by=distant
    frame=cv2.resize(map_assets.bgr[by-110:by+110,bx-110:bx+110],(180,180))
    for i in range(4):
        pose=sm.step(None,frame,2300+i*250)
        assert pose.state=="lost"
        assert (pose.x,pose.y)==anchor


@pytest.mark.parametrize("screen",[(1280,720),(1920,1080),(2560,1440),(3840,2160),(3440,1440),(1400,2240)])
@pytest.mark.parametrize("variant",["base","brightness","blur","center_icon","partial_obstruction","jpeg"])
def test_map_crop_visual_variants_across_screen_sizes(map_assets,screen,variant):
    from tracker.config import default_minimap_roi
    roi=default_minimap_roi(*screen).width
    x,y=3800,1200
    dest=(3830,1185);nx,ny=dest
    im=cv2.resize(map_assets.bgr[ny-110:ny+110,nx-110:nx+110],(roi,roi))
    if variant=="brightness": im=np.clip(im.astype(np.int16)+30,0,255).astype(np.uint8)
    elif variant=="blur":im=cv2.GaussianBlur(im,(5,5),0.9)
    elif variant=="center_icon":cv2.circle(im,(roi//2,roi//2),max(5,roi//11),(240,240,240),-1)
    elif variant=="partial_obstruction":im[roi//2:,:roi//3]=0
    elif variant=="jpeg":
        ok,data=cv2.imencode(".jpg",im,[cv2.IMWRITE_JPEG_QUALITY,35])
        assert ok
        im=cv2.imdecode(data,cv2.IMREAD_COLOR)
    r=MinimapTracker(map_assets).track(im,x,y,220/roi)
    assert r.valid
    assert np.hypot(r.map_x-nx,r.map_y-ny)<=5


def test_no_false_relock_on_seeded_100_far_map_crops_after_loss(map_assets):
    from test_state_machine import FakeBigMap
    rng=np.random.default_rng(271227)
    t=MinimapTracker(map_assets);n=0
    while n<100:
        ax=int(rng.integers(200,5944));ay=int(rng.integers(200,3896))
        bx=int(rng.integers(200,5944));by=int(rng.integers(200,3896))
        if np.hypot(ax-bx,ay-by)<500:continue
        frame=cv2.resize(map_assets.bgr[by-110:by+110,bx-110:bx+110],(180,180))
        if np.std(cv2.cvtColor(frame,cv2.COLOR_BGR2GRAY))<8:continue
        n+=1
        sm=NavStateMachine(AppConfig(minimap_scale=220/180),FakeBigMap([]),t)
        sm.force_locked_for_test(ax,ay)
        for i in range(5):
            sm.step(None,np.zeros((180,180,3),dtype=np.uint8),1000+i*250)
        for ts in (2300,3400):
            pose=sm.step(None,frame,ts)
            assert pose.state=="lost",(n,ax,ay,bx,by,pose)
            assert (pose.x,pose.y)==(ax,ay)


@pytest.mark.asyncio
async def test_recognition_exception_clears_old_pose_on_real_server_loop():
    import asyncio
    class BadMini:
        def track(self,*args,**kw):
            raise RuntimeError("invalid OpenCV frame")
    cfg=AppConfig(minimap_scale=1.2,track_hz=15)
    sm=NavStateMachine(cfg,DummyBig(),BadMini())
    sm.force_locked_for_test(3200,1400)
    from test_state_machine import FakeBigMap
    sm._big=FakeBigMap([])
    app=create_app(sm,config=cfg,frame_provider=lambda need_big:(None,np.zeros((180,180,3),dtype=np.uint8)))
    async with TestClient(TestServer(app)) as c:
        await asyncio.sleep(1.15)
        data=await (await c.get("/api/state")).json()
        assert data["state"]=="lost"
        assert data["confidence"]==0


@pytest.mark.parametrize("anchor,distant",[((2577,379),(3345,322)),((5067,2831),(1298,2073))])
def test_weak_far_teleport_match_cannot_move_old_pose_even_before_lost(map_assets,anchor,distant):
    from test_state_machine import FakeBigMap
    t=MinimapTracker(map_assets)
    sm=NavStateMachine(AppConfig(minimap_scale=220/180),FakeBigMap([]),t)
    sm.force_locked_for_test(*anchor)
    bx,by=distant
    frame=cv2.resize(map_assets.bgr[by-110:by+110,bx-110:bx+110],(180,180))
    for i in range(5):
        pose=sm.step(None,frame,1000+i*250)
        assert (pose.x,pose.y)==anchor
    assert pose.state=="lost"


def test_standalone_roi_selector_auto_primary_keeps_selected_geometry(tmp_path,monkeypatch):
    import tracker.roi_selector as selector
    from tracker.config import load_config
    class Root:
        def __init__(self):self.bindings={}
        def bind(self,event,cb):self.bindings[event]=cb
        def mainloop(self):self.bindings["<Return>"]()
        def __getattr__(self,key):return lambda *a,**kw:None
    class Canvas:
        def __init__(self,*a,**kw):pass
        def __getattr__(self,key):return lambda *a,**kw:1
    fake=SimpleNamespace(monitor_rect={"width":3840,"height":2160,"left":0,"top":0},monitor_index=2,close=lambda:None)
    monkeypatch.setattr(selector,"ScreenCapturer",lambda **kw:fake)
    monkeypatch.setattr(selector,"_enable_dpi_awareness",lambda:None)
    monkeypatch.setattr(selector.tk,"Tk",Root)
    monkeypatch.setattr(selector.tk,"Canvas",Canvas)
    config=tmp_path/"config.json"
    selected=selector.select_minimap_roi(config)
    cfg=load_config(config)
    assert selected is not None
    assert cfg.monitor_index==2
    assert cfg.minimap_roi==selected
    assert cfg.minimap_scale is None
