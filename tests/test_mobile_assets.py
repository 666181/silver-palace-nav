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
            return FetchResponse(status=200, body=b'<html><head></head><body><div id="map"></div><script src="assets/vendor/leaflet/leaflet.js"></script><script src="data.js"></script><script src="main.js"></script></body></html>' , etag='"idx1"')
        if url.endswith("/route.js"):
            return FetchResponse(status=200, body=b"console.log('route');", etag='"rt1"')
        return FetchResponse(status=404, body=b"", etag=None)

    mgr = MobileAssetManager(tmp_path, fetcher=fake_fetch)
    idx_path = mgr.get_or_fetch_gucia_file("index.html")
    assert idx_path is not None and b'<div id="map">'  in idx_path.read_bytes()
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


# Synthetic marker data in the format used by the upstream site's new data.js.
# It deliberately includes out-of-order rows and different column permutations.
COMPACT_DATA_JS = """const markersData = ((tables) => {
  const points = [];
  for (const [fields, columns, records] of tables) {
    for (const row of records) {
      const point = {};
      for (let i = 0; i < fields.length; i++) point[fields[i]] = row[columns[i]];
      points[row[0]] = point;
    }
  }
  return points;
})([[["id","categoryId","itemId","name","pos"],[3,2,5,1,4],[[2,"Chest","chest","T003",[50,60],"chest_white"],[0,"Chest","chest","T001",[10,20],"chest_white"]]],
[["id","categoryId","itemId","pos","indoor"],[1,2,3,4,5],[[1,"T002","chest","chest_white",[30,40],true]]],
[["id","categoryId","itemId","pos","provisional"],[1,2,3,4,5],[[3,"T004","chest","chest_white",[70,80],true]]]]);
"""


def test_compact_format_marker_ids_and_chests():
    from tracker.mobile_assets import parse_surface_chests_from_data_js
    assert parse_marker_ids_from_data_js(COMPACT_DATA_JS) == (
        {"T001", "T002", "T003", "T004"}, {"T001", "T003"}
    )
    chests = parse_surface_chests_from_data_js(COMPACT_DATA_JS)
    assert [c.id for c in chests] == ["T001", "T003"]
    assert [(c.x, c.y) for c in chests] == [(20.0, 4086.0), (60.0, 4046.0)]


def test_compact_format_first_run_sync_and_proxy(tmp_path: Path):
    payload = COMPACT_DATA_JS.encode("utf-8")
    def fetch(url, etag):
        return FetchResponse(status=200, body=payload, etag='"compact"')
    mgr = MobileAssetManager(tmp_path, fetcher=fetch)
    result = mgr.sync_upstream(only_names=["data.js"])
    assert result.warning is None
    assert result.all_marker_ids == {"T001", "T002", "T003", "T004"}
    assert mgr.get_asset_path("data.js").read_bytes() == payload
    assert mgr.get_or_fetch_gucia_file("data.js").read_bytes() == payload
    other = MobileAssetManager(tmp_path / "fresh", fetcher=fetch)
    assert other.get_or_fetch_gucia_file("data.js").read_bytes() == payload
    assert other.get_marker_sets()[1] == {"T001", "T003"}


def test_compact_format_invalid_schema_rejected_without_overwriting(tmp_path: Path):
    invalid = COMPACT_DATA_JS.replace("[3,2,5,1,4]", "[99,2,5,1,4]")
    assert parse_marker_ids_from_data_js(invalid) == (set(), set())
    duplicate = COMPACT_DATA_JS.replace('[0,"Chest"', '[2,"Chest"')
    assert parse_marker_ids_from_data_js(duplicate) == (set(), set())
    executable = COMPACT_DATA_JS.replace("return points;", "throw new Error('unexpected'); return points;")
    assert parse_marker_ids_from_data_js(executable) == (set(), set())
    mgr = MobileAssetManager(tmp_path, fetcher=lambda url, etag: FetchResponse(200, invalid.encode()))
    cache_file = mgr.get_asset_path("data.js")
    cache_file.parent.mkdir(parents=True)
    cache_file.write_text(SAMPLE_DATA_JS_V1, encoding="utf-8")
    assert mgr.sync_upstream(only_names=["data.js"]).warning
    assert cache_file.read_text(encoding="utf-8") == SAMPLE_DATA_JS_V1


def test_compact_format_rejects_truncated_wrong_types_holes_duplicate_ids():
    cases = [
        COMPACT_DATA_JS[:COMPACT_DATA_JS.rfind("]")],
        COMPACT_DATA_JS.replace('[3,2,5,1,4]', '[3,2,5,1,1]'),
        COMPACT_DATA_JS.replace('[3,2,5,1,4]', '[3,2,5,1,true]'),
        COMPACT_DATA_JS.replace('[0,"Chest"', '[999999999999,"Chest"'),
        COMPACT_DATA_JS.replace('"T003"', '"T001"'),
        COMPACT_DATA_JS.replace('["id","categoryId","itemId","name","pos"]', '["id","categoryId","itemId","name","name"]'),
        COMPACT_DATA_JS.replace('[50,60],"chest_white"', '[50,60]'),
        COMPACT_DATA_JS.replace('[0,"Chest"', '[-1,"Chest"'),
        '<html>Cloudflare access denied</html>',
        '',
    ]
    for bad in cases:
        assert parse_marker_ids_from_data_js(bad) == (set(), set())


def test_cold_cache_network_failure_recovers_without_reinstalling(tmp_path: Path):
    online = False
    def fetch(url, etag):
        if not online:
            raise URLError("unreachable")
        return FetchResponse(200, COMPACT_DATA_JS.encode(), '"new"')
    mgr = MobileAssetManager(tmp_path, fetcher=fetch)
    assert mgr.get_or_fetch_gucia_file("data.js") is None
    assert not mgr.get_asset_path("data.js").exists()
    online = True
    assert mgr.get_or_fetch_gucia_file("data.js") is not None
    assert mgr.get_marker_sets()[0] == {"T001", "T002", "T003", "T004"}


def test_corrupted_gucia_cache_repaired_from_valid_mobile_cache_while_offline(tmp_path):
    def offline(url, etag):
        raise URLError("unreachable")
    mgr = MobileAssetManager(tmp_path, fetcher=offline)
    good = mgr.get_asset_path("data.js")
    good.parent.mkdir(parents=True)
    good.write_text(SAMPLE_DATA_JS_V1, encoding="utf-8")
    bad = mgr.gucia_dir / "data.js"
    bad.parent.mkdir(parents=True)
    bad.write_text("const markersData = [", encoding="utf-8")
    assert mgr.get_or_fetch_gucia_file("data.js").read_text(encoding="utf-8") == SAMPLE_DATA_JS_V1
    assert mgr.get_marker_sets()[1] == {"BC0901"}


def test_corrupted_mobile_cache_retries_without_stale_etag(tmp_path):
    seen = []
    def fetch(url, etag):
        if url.endswith("/data.js"):
            seen.append(etag)
            return FetchResponse(200, COMPACT_DATA_JS.encode(), '"new"')
        return FetchResponse(200, b"resource")
    mgr=MobileAssetManager(tmp_path, fetcher=fetch)
    mgr.sync_upstream(only_names=["data.js"])
    mgr.get_asset_path("data.js").write_text("const markersData = [", encoding="utf-8")
    (mgr.gucia_dir / "data.js").write_text("const markersData = [", encoding="utf-8")
    result=mgr.ensure_local_cache()
    assert seen == [None, None]
    assert result.all_marker_ids == {"T001", "T002", "T003", "T004"}
    assert mgr.get_asset_path("data.js").read_text(encoding="utf-8") == COMPACT_DATA_JS


def test_valid_gucia_copy_recovers_marker_index_when_mobile_cache_is_corrupt(tmp_path):
    def offline(url, etag):
        raise URLError("unreachable")
    mgr=MobileAssetManager(tmp_path, fetcher=offline)
    path=mgr.get_asset_path("data.js")
    path.parent.mkdir(parents=True)
    path.write_text("broken", encoding="utf-8")
    good=mgr.gucia_dir/"data.js"
    good.parent.mkdir(parents=True)
    good.write_text(COMPACT_DATA_JS, encoding="utf-8")
    assert mgr.get_or_fetch_gucia_file("data.js") == good
    assert mgr.get_marker_sets()[1] == {"T001", "T003"}
    assert path.read_text(encoding="utf-8") == COMPACT_DATA_JS


def test_compact_format_rejects_missing_or_nonfinite_coordinate():
    for bad in (
        COMPACT_DATA_JS.replace("[50,60]", "[50,NaN]"),
        COMPACT_DATA_JS.replace("[50,60]", "[50,1e999]"),
        COMPACT_DATA_JS.replace("[50,60]", "[50]"),
        COMPACT_DATA_JS.replace("[50,60]", "[50,true]"),
        COMPACT_DATA_JS.replace('"pos"],[3,2,5,1,4]', '"unexpected"],[3,2,5,1,4]'),
    ):
        assert parse_marker_ids_from_data_js(bad) == (set(), set())
