from pathlib import Path
from urllib.error import URLError

import cv2
import numpy as np

from tracker.mobile_assets import (
    FetchResponse,
    MobileAssetManager,
    parse_marker_ids_from_data_js,
)

SAMPLE_DATA_JS_V1 = """// Gucia Library
const REWARD_TEMPLATES = {};
const categories = [];
const markersData = [
  {"id":"BC0901","categoryId":"chest","itemId":"chest_white","name":"基础宝箱-首冠区","pos":[2086,1836],"collected":false},
  {"id":"IN0101","categoryId":"chest","itemId":"chest_white","name":"下水道宝箱-桥前区","pos":[1000,1000],"indoor":true,"collected":false},
  {"id":"PR0001","categoryId":"chest","itemId":"chest_white","name":"待核实-临河区","pos":[1200,1200],"provisional":true,"collected":false}
];
"""

SAMPLE_DATA_JS_V2 = """// Gucia Library v2
const markersData = [
  {"id":"BC0901","categoryId":"chest","itemId":"chest_white","name":"基础宝箱-首冠区","pos":[2086,1836],"collected":false},
  {"id":"SF0208","categoryId":"chest","itemId":"chest_safe","name":"保险箱-桥前区","pos":[3123,2314],"collected":false},
  {"id":"IN0101","categoryId":"chest","itemId":"chest_white","name":"下水道宝箱-桥前区","pos":[1000,1000],"indoor":true,"collected":false}
];
"""


def _encode_webp(h: int, w: int, val: int = 128) -> bytes:
    img = np.full((h, w, 3), val, dtype=np.uint8)
    ok, buf = cv2.imencode(".webp", img)
    assert ok
    return buf.tobytes()


def test_parse_marker_ids_from_data_js_splits_surface_and_indoor():
    all_ids, surface_ids = parse_marker_ids_from_data_js(SAMPLE_DATA_JS_V1)
    assert all_ids == {"BC0901", "IN0101", "PR0001"}
    assert surface_ids == {"BC0901"}


def test_sync_upstream_304_not_modified_and_200_atomic_update(tmp_path: Path):
    store = {
        "data.js": (b'"etag-d1"', SAMPLE_DATA_JS_V1.encode("utf-8")),
        "leaflet.js": (b'"etag-lj1"', b"window.L={};"),
        "leaflet.css": (b'"etag-lc1"', b".leaflet-container{}"),
    }
    seen_if_none_match: list[tuple[str, str | None]] = []

    def fake_fetch(url: str, if_none_match: str | None) -> FetchResponse:
        for key, (etag_b, body) in store.items():
            if url.endswith(key):
                etag = etag_b.decode("utf-8")
                seen_if_none_match.append((key, if_none_match))
                if if_none_match == etag:
                    return FetchResponse(status=304, body=b"", etag=etag)
                return FetchResponse(status=200, body=body, etag=etag)
        return FetchResponse(status=304, body=b"", etag=None)

    mgr = MobileAssetManager(tmp_path, fetcher=fake_fetch)
    res1 = mgr.sync_upstream(include_map_webp=False)
    assert res1.offline is False
    assert set(res1.updated_files) == {"data.js", "leaflet.js", "leaflet.css"}
    assert res1.surface_marker_ids == {"BC0901"}
    assert mgr.get_etag("data.js") == '"etag-d1"'

    # Second sync with unchanged ETags -> 304 zero transfer
    res2 = mgr.sync_upstream(include_map_webp=False)
    assert res2.offline is False
    assert res2.updated_files == []
    assert ("data.js", '"etag-d1"') in seen_if_none_match

    # Upstream updates data.js with new ETag and new marker
    store["data.js"] = (b'"etag-d2"', SAMPLE_DATA_JS_V2.encode("utf-8"))
    res3 = mgr.sync_upstream(include_map_webp=False)
    assert res3.updated_files == ["data.js"]
    assert res3.surface_marker_ids == {"BC0901", "SF0208"}
    assert res3.all_marker_ids == {"BC0901", "SF0208", "IN0101"}
    assert mgr.get_etag("data.js") == '"etag-d2"'


def test_sync_upstream_rejects_wrong_dimension_map_webp(tmp_path: Path):
    existing_map = tmp_path / "map.webp"
    existing_bytes = _encode_webp(32, 32, val=42)
    existing_map.write_bytes(existing_bytes)

    bad_webp = _encode_webp(128, 128, val=200)

    def fake_fetch(url: str, if_none_match: str | None) -> FetchResponse:
        if url.endswith("map.webp"):
            return FetchResponse(status=200, body=bad_webp, etag='"etag-bad-dim"')
        return FetchResponse(status=304, body=b"", etag=None)

    mgr = MobileAssetManager(tmp_path, fetcher=fake_fetch)
    res = mgr.sync_upstream(include_map_webp=True, only_names=["map.webp"])
    assert "map.webp" not in res.updated_files
    assert res.warning is not None and "6144" in res.warning
    assert existing_map.read_bytes() == existing_bytes


def test_sync_upstream_offline_preserves_existing_cache(tmp_path: Path):
    cache_dir = tmp_path / "mobile_cache"
    cache_dir.mkdir(parents=True)
    cached_data = cache_dir / "data.js"
    cached_data.write_text(SAMPLE_DATA_JS_V1, encoding="utf-8")

    def failing_fetch(url: str, if_none_match: str | None) -> FetchResponse:
        raise URLError("offline")

    mgr = MobileAssetManager(tmp_path, fetcher=failing_fetch)
    res = mgr.sync_upstream(include_map_webp=False)
    assert res.offline is True
    assert res.updated_files == []
    assert cached_data.read_text(encoding="utf-8") == SAMPLE_DATA_JS_V1
    assert res.surface_marker_ids == {"BC0901"}


def test_subasset_icon_and_screenshot_cache_and_traversal_block(tmp_path: Path):
    calls: list[str] = []

    def fake_fetch(url: str, if_none_match: str | None) -> FetchResponse:
        calls.append(url)
        if url.endswith("/assets/icons/chest_basic.svg"):
            return FetchResponse(status=200, body=b"<svg></svg>", etag='"i1"')
        if url.endswith("/assets/screenshots/Bridgehead/SF0208.webp"):
            return FetchResponse(status=200, body=b"RIFF\x00\x00\x00\x00WEBPVP8 ", etag='"s1"')
        return FetchResponse(status=404, body=b"", etag=None)

    mgr = MobileAssetManager(tmp_path, fetcher=fake_fetch)
    p1 = mgr.get_or_fetch_subasset("icons", "chest_basic.svg")
    assert p1 is not None and p1.read_bytes() == b"<svg></svg>"
    # Second call uses disk cache without refetching
    p2 = mgr.get_or_fetch_subasset("icons", "chest_basic.svg")
    assert p2 == p1 and len(calls) == 1

    s1 = mgr.get_or_fetch_subasset("screenshots", "Bridgehead/SF0208.webp")
    assert s1 is not None and s1.read_bytes().startswith(b"RIFF")

    # Path traversal or invalid extensions rejected cleanly
    assert mgr.get_or_fetch_subasset("icons", "../secret.txt") is None
    assert mgr.get_or_fetch_subasset("icons", "sub/chest.svg") is None
    assert mgr.get_or_fetch_subasset("screenshots", "../../windows/win.ini") is None


def test_gucia_site_file_proxy_caches_html_js_and_blocks_traversal(tmp_path: Path):
    calls: list[str] = []

    def fake_fetch(url: str, if_none_match: str | None) -> FetchResponse:
        calls.append(url)
        if url.endswith("/"):
            return FetchResponse(status=200, body=b"<html><head></head><body>ok</body></html>", etag='"idx1"')
        if url.endswith("/route.js"):
            return FetchResponse(status=200, body=b"console.log('route');", etag='"rt1"')
        return FetchResponse(status=404, body=b"", etag=None)

    mgr = MobileAssetManager(tmp_path, fetcher=fake_fetch)
    idx_path = mgr.get_or_fetch_gucia_file("index.html")
    assert idx_path is not None and b"<body>ok</body>" in idx_path.read_bytes()
    rt_path = mgr.get_or_fetch_gucia_file("route.js")
    assert rt_path is not None and b"route" in rt_path.read_bytes()
    # Second request served from local cache without network
    assert mgr.get_or_fetch_gucia_file("route.js") == rt_path
    assert len(calls) == 2
    # Traversal blocked
    assert mgr.get_or_fetch_gucia_file("../config.json") is None
    assert mgr.get_or_fetch_gucia_file("assets/../../secret.txt") is None


def test_gucia_data_js_proxy_rejects_corrupt_html_captive_portal(tmp_path: Path):
    cache = tmp_path / "mobile_cache"
    cache.mkdir(parents=True)
    (cache / "data.js").write_text(SAMPLE_DATA_JS_V1, encoding="utf-8")
    gucia = tmp_path / "gucia_cache"
    gucia.mkdir(parents=True)
    (gucia / "data.js").write_text(SAMPLE_DATA_JS_V1, encoding="utf-8")

    def portal_fetch(url: str, if_none_match: str | None) -> FetchResponse:
        return FetchResponse(status=200, body=b"<html>WiFi Login Portal</html>", etag='"bad"')

    mgr = MobileAssetManager(tmp_path, fetcher=portal_fetch)
    res_path = mgr.get_or_fetch_gucia_file("data.js", revalidate=True)
    # Must preserve existing valid data.js on both caches
    assert res_path is not None
    assert "BC0901" in (gucia / "data.js").read_text(encoding="utf-8")
    assert "BC0901" in (cache / "data.js").read_text(encoding="utf-8")
