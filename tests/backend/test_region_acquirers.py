"""区域取数（Strategy 模式）测试：PBF 优先、Overpass 降级、产物缓存、互不耦合。

全部打桩外网（下载/Overpass 拉取），验证两源通过同一 RegionSource 接口、
`acquire_region` 按注册表顺序尝试。
"""

from __future__ import annotations

import pytest

import travel.region_acquirers as ra
from travel import tilemanifest as tm
from travel.routing import RouteEdge, RoutingGraph

from pmtiles.writer import Writer
from pmtiles.tile import Compression, TileType, zxy_to_tileid


def _valid_pmtiles(path, bounds_swnE=(30.0, 103.5, 30.5, 104.0), z=10):
    """写一份 read_header 可解析的合法微 pmtiles（非 clustered）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    s, w, n, e = bounds_swnE
    with open(path, "wb") as f:
        wr = Writer(f)
        wr.write_tile(zxy_to_tileid(z, 0, 0), b"tile")
        wr.finalize({
            "tile_type": TileType.MVT,
            "tile_compression": Compression.NONE,
            "min_lon_e7": int(w * 1e7), "min_lat_e7": int(s * 1e7),
            "max_lon_e7": int(e * 1e7), "max_lat_e7": int(n * 1e7),
        }, {"name": "test"})
        f.seek(96)
        f.write(b"\x00")
    return path


@pytest.fixture()
def fake_slice(monkeypatch):
    """打桩 tilebuild.slice_pbf：落一份合法 pmtiles，记录调用（免真跑 tilemaker）。"""
    calls: list[dict] = []

    def fake(pbf, out, profile="cycling", bbox=None, maxzoom=None):
        bounds = (bbox[1], bbox[0], bbox[2], bbox[3]) if bbox else (30.0, 103.5, 30.5, 104.0)
        _valid_pmtiles(out, bounds_swnE=bounds, z=max(0, (maxzoom or 10) - 4))
        calls.append({"out": out, "bbox": bbox, "maxzoom": maxzoom})
        return out

    monkeypatch.setattr(ra.tb, "slice_pbf", fake)
    return calls


# 合成 Overpass「路网」JSON：node 1/2 + cycleway way
SYNTH = {
    "elements": [
        {"type": "node", "id": 1, "lat": 30.0, "lon": 100.0},
        {"type": "node", "id": 2, "lat": 30.0, "lon": 100.01},
        {"type": "way", "id": 10, "nodes": [1, 2], "tags": {"highway": "cycleway"}},
    ]
}


def test_geofabrik_first_then_overpass_fallback(tmp_path, monkeypatch):
    # Geofabrik 缺省级 id → 必然不可用（不联网）；Overpass 打桩后接管并建包到缓存
    monkeypatch.setattr("travel.overpass_build.fetch_overpass_roads", lambda bbox: SYNTH)
    spec = ra.spec_from_city({"id": 88, "name": "测试市", "lat": 30.5, "lng": 104.0})
    products = ra.acquire_region(spec, tmp_path)
    assert products.source == "overpass"
    assert products.tiles_path is None  # Overpass 源不产瓦片（在线瓦片兜底）
    assert products.pack_path is not None and products.pack_path.exists()
    # 再次调用 → 缓存命中（pack 已存在），仍由 Overpass 源返回、不再拉取
    products2 = ra.acquire_region(spec, tmp_path)
    assert products2.source == "overpass"
    assert products2.pack_path == products.pack_path


def test_geofabrik_builds_pack_when_available(tmp_path, monkeypatch, fake_slice):
    # 本地已有覆盖该区域的 PBF（按 header bbox 找，认范围不认名）→ 建路网包 + 补切底图；**不下载**
    from pbf_fixture import mk_osm_pbf

    downloaded: list = []
    monkeypatch.setattr(ra, "_http_download", lambda *a, **k: downloaded.append(a))

    def fake_pbf(path, bbox=None):
        g = RoutingGraph()
        g.add_node(1, 30.0, 100.0)
        g.add_node(2, 30.0, 100.01)
        g.add_edge(1, RouteEdge(2, 1000, "cycleway"))
        g.add_edge(2, RouteEdge(1, 1000, "cycleway"))
        return g

    monkeypatch.setattr("travel.packbuild.pbf_to_graph", fake_pbf)
    # 异名 + 嵌套目录的本地 PBF，header 覆盖四川（含成都 city_bbox）
    mk_osm_pbf(tmp_path / "pbf" / "asia" / "china" / "sichuan-261006.osm.pbf", (26.04, 97.31, 34.33, 108.55))
    spec = ra.RegionSpec(city_id="c1", city_name="成都", lat=30.6, lng=104.0)
    products = ra.acquire_region(spec, tmp_path)
    assert products.source == "geofabrik"  # 走 PBF 源，不落到 Overpass
    assert products.pack_path is not None and products.pack_path.exists()
    assert products.pack_path.parent.name == "c1"
    assert products.tiles_path is not None
    assert products.tiles_error is None
    assert (tmp_path / "regions" / "sichuan_low.pmtiles").exists()
    assert downloaded == []  # 绝不自动下载


def test_geofabrik_raises_when_no_local_pbf(tmp_path, monkeypatch):
    """无本地 PBF → RegionUnavailable（提示去设置下载），不下载。"""
    downloaded: list = []
    monkeypatch.setattr(ra, "_http_download", lambda *a, **k: downloaded.append(a))
    spec = ra.RegionSpec(city_id="c1", city_name="成都", lat=30.6, lng=104.0)
    with pytest.raises(ra.RegionUnavailable, match="设置"):
        ra.GeofabrikPbfSource().ensure_region(spec, tmp_path)
    assert downloaded == []


def test_geofabrik_index_spatial_resolve(monkeypatch):
    # 空间解析（任意国家通用，无内建省市表）：打桩索引，取覆盖该点且 bbox 最小的 extract
    idx = ra.GeofabrikIndex()
    monkeypatch.setattr(idx, "_ensure", lambda: None)
    idx._features = [
        {"properties": {"urls": {"pbf": "https://x/asia/china-latest.osm.pbf"}, "bbox": [97, 25, 108, 36]}},
        {"properties": {"urls": {"pbf": "https://x/asia/china/sichuan-latest.osm.pbf"}, "bbox": [97, 26, 105, 34]}},
        {"properties": {"urls": {"pbf": "https://x/europe/france-latest.osm.pbf"}, "bbox": [-1, 41, 10, 52]}},
    ]
    # 成都 → 更小的四川 extract；巴黎 → 法国 extract；南美某点 → 无匹配 None
    assert idx.resolve_extract_url(30.6, 104.0) == "https://x/asia/china/sichuan-latest.osm.pbf"
    assert idx.resolve_extract_url(48.8, 2.3) == "https://x/europe/france-latest.osm.pbf"
    assert idx.resolve_extract_url(-40, -70) is None


def test_region_ensure_endpoint_flow(tmp_path, monkeypatch):
    """切城市取数端点：任务完成 → 状态 done + Archive.region_id 切到该规划区域。"""
    import time

    from fastapi.testclient import TestClient

    import travel.api as api
    from travel.main import create_app

    spec = ra.RegionSpec(city_id="c1", city_name="成都", lat=30.6, lng=104.0)
    monkeypatch.setattr(api, "build_spec", lambda city: spec)

    def fake_acquire(spec_, root, progress=None, sources=None):
        if progress:
            progress("拉取中…", 0.5)
        return ra.RegionProducts(source="overpass", pack_path=None)

    monkeypatch.setattr(api, "acquire_region", fake_acquire)

    app = create_app(tmp_path)
    with TestClient(app) as c:
        r = c.post("/api/regions/ensure", json={"city": {"name": "成都", "lat": 30.6, "lng": 104.0}})
        assert r.status_code == 200
        job = r.json()["job_id"]
        st = None
        for _ in range(100):
            st = c.get(f"/api/regions/ensure/{job}").json()
            if st["state"] != "running":
                break
            time.sleep(0.02)
        assert st["state"] == "done"
        assert st["source"] == "overpass"
        assert app.state.archive.region_id == "c1"  # 已切到该规划区域


def test_acquire_region_all_sources_fail(tmp_path, monkeypatch):
    # 两源都失败 → RegionUnavailable，不带半点产物
    monkeypatch.setattr(ra, "_http_download", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")))
    monkeypatch.setattr(
        "travel.overpass_build.fetch_overpass_roads",
        lambda bbox: (_ for _ in ()).throw(RuntimeError("overpass down")),
    )
    spec = ra.RegionSpec(
        city_id="x",
        city_name="x",
        lat=0,
        lng=0,
        geofabrik_url="https://download.geofabrik.de/asia/china/sichuan-latest.osm.pbf",
    )
    import pytest

    with pytest.raises(ra.RegionUnavailable):
        ra.acquire_region(spec, tmp_path)
    assert not (tmp_path / "regions" / "x" / "pack.json").exists()


# ---------- 矢量底图切片（_ensure_vector_tiles） ----------

def _spec_with_pbf(tmp_path, bbox=(30.0, 103.5, 30.5, 104.0)):
    pbf = tmp_path / "pbf" / "asia" / "china" / "sichuan-261006.osm.pbf"
    pbf.parent.mkdir(parents=True, exist_ok=True)
    pbf.write_bytes(b"pbf")
    spec = ra.RegionSpec(city_id="c1", city_name="成都", lat=30.2, lng=103.7, bbox=bbox)
    return spec, pbf


def test_ensure_vector_tiles_low_and_high(tmp_path, fake_slice):
    spec, pbf = _spec_with_pbf(tmp_path)
    tiles_path, err = ra._ensure_vector_tiles(spec, tmp_path, pbf)
    assert err is None
    assert tiles_path == tmp_path / "tmp" / "tiles_hi"
    # 低档落盘 + 登记
    assert (tmp_path / "regions" / "sichuan_low.pmtiles").exists()
    regions = tm.load_manifest(tmp_path)
    assert [r["id"] for r in regions] == ["sichuan"]
    # 高档：bbox 吸附到的 4 个格都切了，且 bbox 用 tilemaker 口径 (minlon,minlat,maxlon,maxlat)
    low_calls = [c for c in fake_slice if c["maxzoom"] == 10]
    hi_calls = [c for c in fake_slice if c["maxzoom"] == 16]
    assert len(low_calls) == 1 and low_calls[0]["bbox"] is None
    assert len(hi_calls) == 4
    assert hi_calls[0]["bbox"] == (103.5, 30.0, 104.0, 30.5)  # (w,s,e,n)
    for c in hi_calls:
        assert c["out"].parent == tiles_path and c["out"].suffix == ".pmtiles"


def test_ensure_vector_tiles_reuses_existing_cells(tmp_path, fake_slice):
    spec, pbf = _spec_with_pbf(tmp_path)
    ra._ensure_vector_tiles(spec, tmp_path, pbf)
    first = len(fake_slice)
    # 再跑一次：低档已存在、格已在 → 不再切
    ra._ensure_vector_tiles(spec, tmp_path, pbf)
    assert len(fake_slice) == first


def test_ensure_vector_tiles_swallows_errors(tmp_path, monkeypatch):
    spec, pbf = _spec_with_pbf(tmp_path)

    def boom(*_a, **_k):
        raise ValueError("缺 tilemaker")

    monkeypatch.setattr(ra.tb, "slice_pbf", boom)
    tiles_path, err = ra._ensure_vector_tiles(spec, tmp_path, pbf)
    assert tiles_path is None
    assert err and "底图切片不可用" in err


def test_geofabrik_tiles_failure_keeps_pack(tmp_path, monkeypatch):
    """切片失败不影响路网包：pack 仍 ok，tiles_error 有值、tiles_path None。"""
    pbf = tmp_path / "pbf" / "sichuan-261006.osm.pbf"
    pbf.parent.mkdir(parents=True, exist_ok=True)
    pbf.write_bytes(b"pbf")
    pack = tmp_path / "regions" / "c1" / "pack.json"
    pack.parent.mkdir(parents=True, exist_ok=True)
    pack.write_text("{}", encoding="utf-8")  # pack 缓存命中

    def boom(*_a, **_k):
        raise ValueError("缺 tilemaker")

    monkeypatch.setattr(ra.tb, "slice_pbf", boom)
    spec = ra.RegionSpec(
        city_id="c1",
        city_name="成都",
        lat=30.2,
        lng=103.7,
        geofabrik_url="sichuan-261006.osm.pbf",
    )
    products = ra.acquire_region(spec, tmp_path)
    assert products.source == "geofabrik"
    assert products.pack_path == pack and pack.exists()
    assert products.tiles_path is None
    assert products.tiles_error and "底图切片不可用" in products.tiles_error