"""tileserver：PMTiles header 解析 + 多区域并集路由（不依赖 tilemaker，用微 fixture）。

fixture 由 ``pmtiles.writer.Writer`` 造：**乱序写** tile（降序）以触发 ``clustered=False``，
与 tilemaker 真实产物一致（手写读取器只接受非 clustered）。
"""

from __future__ import annotations

import pytest

from pbf_fixture import mk_osm_pbf

from travel import tilemanifest as tm
from travel import tileserver as ts

from pmtiles.writer import Writer
from pmtiles.tile import Compression, TileType, zxy_to_tileid


def _mk(path, tiles, bounds, clustered=False):
    """造微 pmtiles：``tiles`` = [(z,x,y,bytes)]；``bounds`` = (s,w,n,e)。

    ``clustered=False``（默认，仿 tilemaker 产物）→ finalize 后把 header 的 clustered 字节
    （offset 96）置 0（读取器查目录不依赖该位，仅作合法性门）；``clustered=True`` → 保留。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    s, w, n, e = bounds
    with open(path, "wb") as f:
        writer = Writer(f)
        for z, x, y, data in sorted(tiles, key=lambda t: zxy_to_tileid(*t[:3])):
            writer.write_tile(zxy_to_tileid(z, x, y), data)
        header = {
            "tile_type": TileType.MVT,
            "tile_compression": Compression.NONE,
            "min_lon_e7": int(w * 1e7),
            "min_lat_e7": int(s * 1e7),
            "max_lon_e7": int(e * 1e7),
            "max_lat_e7": int(n * 1e7),
        }
        writer.finalize(header, {"name": "test"})
        if not clustered:
            f.seek(96)
            f.write(b"\x00")
    return path


def _pad(bbox, d):
    s, w, n, e = bbox
    return (s - d, w - d, n + d, e + d)


# ---------- header ----------

def test_read_header_parses_bounds_and_zoom(tmp_path):
    p = _mk(tmp_path / "a.pmtiles", [(3, 4, 4, b"x")], (10.0, 100.0, 11.0, 101.0))
    h = ts.read_header(p)
    assert h["clustered"] is False
    assert h["tile_compression"] == int(Compression.NONE.value)
    assert h["minzoom"] == 3 and h["maxzoom"] == 3
    assert h["bounds"] == pytest.approx((10.0, 100.0, 11.0, 101.0))


def test_read_header_rejects_non_pmtiles(tmp_path):
    p = tmp_path / "bad.pmtiles"
    p.write_bytes(b"not a pmtiles file" + b"\x00" * 200)
    with pytest.raises(ValueError):
        ts.read_header(p)


def test_reader_rejects_clustered(tmp_path):
    p = _mk(tmp_path / "c.pmtiles", [(3, 4, 4, b"x")], (0.0, 0.0, 1.0, 1.0), clustered=True)
    with pytest.raises(ValueError, match="clustered"):
        ts.PmtilesReader(p)


# ---------- tile_bounds ----------

def test_tile_bounds_center_and_orientation():
    s, w, n, e = ts.tile_bounds(0, 0, 0)
    assert (s, w, n, e) == pytest.approx((-85.05112878, -180.0, 85.05112878, 180.0))
    # z1 (1,0) 是东北象限：north 应 > 0，south 应 == 0（赤道）
    s, w, n, e = ts.tile_bounds(1, 1, 0)
    assert n > 0 and s == pytest.approx(0.0, abs=1e-9) and w == pytest.approx(0.0, abs=1e-9)


# ---------- TileRouter 并集 ----------

def test_router_empty_root(tmp_path):
    r = ts.TileRouter(tmp_path)
    assert r.archives() == []
    assert r.union_bounds() is None
    assert r.tile(3, 4, 4) is None
    assert r.coverage() == {"regions": [], "bounds": None}


def test_router_serves_and_out_of_bounds(tmp_path):
    Q = (3, 4, 4)
    qb = ts.tile_bounds(*Q)
    _mk(tmp_path / "tiles" / "region.pmtiles", [(*Q, b"PROV")], _pad(qb, 5.0))
    r = ts.TileRouter(tmp_path)
    assert r.tile(*Q) == b"PROV"
    assert r.tile(3, 0, 0) is None  # 远处无覆盖
    cov = r.coverage()
    assert cov["bounds"] is not None
    assert cov["regions"][0]["kind"] == "legacy"


def test_router_notices_new_temp_cell(tmp_path):
    """刚切好的 tmp/tiles_hi/*.pmtiles 无需 manifest 变动即可被路由看见（盯目录 mtime）。

    回归：曾出现"切片完成却仍 204"——路由只比 manifest/legacy mtime，新增临时高档格不可见。
    """
    Q = (3, 4, 4)
    qb = ts.tile_bounds(*Q)
    r = ts.TileRouter(tmp_path)  # 先建路由器（此刻 temp 目录不存在 → archives 空）
    _mk(tmp_path / "tiles" / "region.pmtiles", [(0, 0, 0, b"X")], _pad(qb, 5.0))  # 只覆盖 z0
    assert r.tile(*Q) is None  # z3 尚无覆盖
    # 新增一个临时高档格（只动 tmp/tiles_hi/，不改 manifest/legacy）
    _mk(tmp_path / "tmp" / "tiles_hi" / "cell.pmtiles", [(*Q, b"HI")], _pad(qb, 0.5))
    assert r.tile(*Q) == b"HI"  # 无需重建路由器即可见


def test_router_smaller_bbox_wins(tmp_path):
    Q = (3, 4, 4)
    qb = ts.tile_bounds(*Q)
    _mk(tmp_path / "tiles" / "region.pmtiles", [(*Q, b"PROV")], _pad(qb, 5.0))
    # 小框（城市）套在大框（省）里 → 小框优先
    _mk(tmp_path / "regions" / "city_low.pmtiles", [(*Q, b"CITY")], _pad(qb, 1.0))
    tm.upsert_region(tmp_path, {
        "id": "city", "label": "城", "path": "regions/city_low.pmtiles",
        "bbox": list(_pad(qb, 1.0)), "minzoom": 3, "maxzoom": 3, "profile": "cycling"})
    r = ts.TileRouter(tmp_path)
    assert r.tile(*Q) == b"CITY"


def test_router_falls_through_when_small_empty(tmp_path):
    Q = (3, 4, 4)
    qb = ts.tile_bounds(*Q)
    _mk(tmp_path / "tiles" / "region.pmtiles", [(*Q, b"PROV")], _pad(qb, 5.0))
    # 小框覆盖该处但自身没有这张瓦片（只有相邻瓦片）→ 落到大框
    _mk(tmp_path / "regions" / "city_low.pmtiles", [(3, 4, 3, b"OTHER")], _pad(qb, 1.0))
    tm.upsert_region(tmp_path, {
        "id": "city", "path": "regions/city_low.pmtiles",
        "bbox": list(_pad(qb, 1.0)), "minzoom": 3, "maxzoom": 3})
    r = ts.TileRouter(tmp_path)
    assert r.tile(*Q) == b"PROV"


def test_router_temp_dir_scanned_and_kind(tmp_path):
    Q = (3, 4, 4)
    qb = ts.tile_bounds(*Q)
    _mk(tmp_path / "tmp" / "tiles_hi" / "3.0_0.0.pmtiles", [(*Q, b"HID")], _pad(qb, 1.0))
    r = ts.TileRouter(tmp_path)
    assert r.tile(*Q) == b"HID"
    kinds = {a["id"]: a["kind"] for a in r.archives()}
    assert kinds["3.0_0.0"] == "temp"


def test_router_zoom_gating(tmp_path):
    Q = (6, 32, 32)
    qb = ts.tile_bounds(*Q)
    _mk(tmp_path / "tiles" / "region.pmtiles", [(*Q, b"Z6")], _pad(qb, 5.0))
    r = ts.TileRouter(tmp_path)
    assert r.tile(*Q) == b"Z6"
    assert r.tile(9, 256, 256) is None  # 该档 maxzoom 之外 → 不命中


def test_router_reloads_on_new_manifest(tmp_path):
    r = ts.TileRouter(tmp_path)
    assert r.tile(3, 4, 4) is None
    Q = (3, 4, 4)
    qb = ts.tile_bounds(*Q)
    _mk(tmp_path / "regions" / "late_low.pmtiles", [(*Q, b"LATE")], _pad(qb, 1.0))
    tm.upsert_region(tmp_path, {
        "id": "late", "path": "regions/late_low.pmtiles",
        "bbox": list(_pad(qb, 1.0)), "minzoom": 3, "maxzoom": 3})
    # 同一 router 实例，下次请求 stat 到 manifest 变化 → 自动重载
    assert r.tile(*Q) == b"LATE"


def test_router_boundary_tile_touching(tmp_path):
    # 存档 bounds 恰为某瓦片框 → 该瓦片仍应命中（闭区间）
    Q = (3, 4, 4)
    qb = ts.tile_bounds(*Q)
    _mk(tmp_path / "tiles" / "region.pmtiles", [(*Q, b"EDGE")], qb)
    r = ts.TileRouter(tmp_path)
    assert r.tile(*Q) == b"EDGE"


def test_router_skips_clustered_archive(tmp_path):
    Q = (3, 4, 4)
    qb = ts.tile_bounds(*Q)
    _mk(tmp_path / "tiles" / "region.pmtiles", [(*Q, b"OK")], _pad(qb, 5.0), clustered=True)
    r = ts.TileRouter(tmp_path)
    assert r.archives() == []  # clustered 档被跳过
    assert r.tile(*Q) is None


def test_wrappers_read_tile_and_coverage(tmp_path):
    Q = (3, 4, 4)
    qb = ts.tile_bounds(*Q)
    _mk(tmp_path / "tiles" / "region.pmtiles", [(*Q, b"X")], _pad(qb, 5.0))
    assert ts.read_tile(tmp_path, *Q) == b"X"
    cov = ts.read_coverage(tmp_path)
    assert cov["regions"][0]["id"] == "legacy"


# ---------- HTTP 端点（/api/tiles/*） ----------

def _client_with_legacy(tmp_path, bounds=None):
    from fastapi.testclient import TestClient

    from travel.main import create_app

    Q = (3, 4, 4)
    qb = ts.tile_bounds(*Q)
    _mk(tmp_path / "tiles" / "region.pmtiles", [(*Q, b"PROV")], bounds or _pad(qb, 5.0))
    return TestClient(create_app(tmp_path)), Q


def test_endpoint_tile_hit_miss_invalid(tmp_path):
    client, Q = _client_with_legacy(tmp_path)
    with client as c:
        r = c.get(f"/api/tiles/{Q[0]}/{Q[1]}/{Q[2]}")
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("application/vnd.mapbox-vector-tile")
        assert r.content == b"PROV"
        assert c.get("/api/tiles/3/0/0").status_code == 204  # 出覆盖
        assert c.get("/api/tiles/3/9/0").status_code == 400  # x 越界
        assert c.get("/api/tiles/-1/0/0").status_code == 400  # z 非法


def test_endpoint_coverage(tmp_path):
    client, Q = _client_with_legacy(tmp_path)
    with client as c:
        cov = c.get("/api/tiles/coverage").json()
        assert cov["bounds"] is not None
        assert cov["regions"][0]["id"] == "legacy"
        assert cov["regions"][0]["kind"] == "legacy"


def test_endpoint_plan_local_pbf_present(tmp_path):
    """plan 不联网：pbf_present 仅由**本地** PBF（按 header bbox，认范围不认名）决定。"""
    client, Q = _client_with_legacy(tmp_path, bounds=(25.0, 100.0, 35.0, 110.0))
    # 本地放一份覆盖四川的 PBF（异名、嵌套目录也一样能被找到）
    mk_osm_pbf(tmp_path / "pbf" / "asia" / "china" / "sichuan-261006.osm.pbf", (26.04, 97.31, 34.33, 108.55))
    with client as c:
        body = c.post("/api/tiles/plan", json={"bbox": [30.0, 103.5, 30.5, 104.0]}).json()
        assert body["covered"] is True  # 落在 legacy 覆盖内
        assert body["pbf_present"] is True
        assert set(body["cells"]) == {"30.0_103.5", "30.0_104.0", "30.5_103.5", "30.5_104.0"}
        assert body["est_bytes"] is None  # 不联网取大小
        assert body["pbf_url"] is None


def test_endpoint_plan_null_bbox(tmp_path):
    client, Q = _client_with_legacy(tmp_path)
    with client as c:
        body = c.post("/api/tiles/plan", json={"bbox": None}).json()
        assert body == {
            "covered": True, "pbf_present": True, "covered_by_existing_pbf": True,
            "pbf_url": None, "est_bytes": None, "cells": [],
        }


def test_endpoint_ensure_no_pbf_no_download(tmp_path, monkeypatch):
    """缺本地 PBF → ensure 直接返回 ``no_pbf``（不入队、**绝不下载**）。"""
    from fastapi.testclient import TestClient

    from travel.main import create_app

    called = []
    monkeypatch.setattr("travel.api._http_download", lambda *a, **k: called.append(a))
    client = TestClient(create_app(tmp_path))
    with client as c:
        body = c.post("/api/tiles/ensure", json={"bbox": [30.0, 103.5, 30.5, 104.0]}).json()
        assert body["state"] == "no_pbf"
        assert body["job_id"] is None
        assert "设置" in body["message"]
    assert called == []  # 绝不自动下载


def test_endpoint_regions_ensure_does_not_download(tmp_path, monkeypatch):
    """切城市（/regions/ensure）同样不自动下载 PBF（`_http_download` 未被调用）。"""
    from fastapi.testclient import TestClient

    from travel.main import create_app

    called = []
    monkeypatch.setattr("travel.region_acquirers._http_download", lambda *a, **k: called.append(a))
    # 索引不可达（离线）→ 不解析 URL；无本地 PBF → Geofabrik 源直接报"去设置下载"
    monkeypatch.setattr("travel.api.resolve_extract", lambda lat, lng: None)
    monkeypatch.setattr("travel.region_acquirers._GEOFABRIK_INDEX.resolve_extract_url", lambda lat, lng: None)
    # Overpass 降级也打掉（避免真联网）
    def _no_overpass(*a, **k):
        raise RuntimeError("offline")

    monkeypatch.setattr("travel.overpass_build.fetch_overpass_roads", _no_overpass)
    client = TestClient(create_app(tmp_path))
    with client as c:
        jid = c.post("/api/regions/ensure", json={"city": {"name": "成都", "lat": 30.6, "lng": 104.0}}).json()["job_id"]
        import time

        st = None
        for _ in range(200):
            st = c.get(f"/api/regions/ensure/{jid}").json()
            if st["state"] != "running":
                break
            time.sleep(0.02)
        assert st["state"] == "failed"
    assert called == []


# ---------- /api/pbf 管理端点（本地清单 / 删除；resolve/download 需联网，单独打桩） ----------

def test_endpoint_pbf_list_and_delete(tmp_path):
    from fastapi.testclient import TestClient

    from travel.main import create_app

    mk_osm_pbf(tmp_path / "pbf" / "asia" / "china" / "sichuan-261006.osm.pbf", (26.04, 97.31, 34.33, 108.55))
    with TestClient(create_app(tmp_path)) as c:
        items = c.get("/api/pbf").json()["items"]
        assert len(items) == 1
        assert items[0]["province"] == "sichuan"
        assert items[0]["bbox"] == pytest.approx([26.04, 97.31, 34.33, 108.55], abs=1e-6)
        d = c.request("DELETE", "/api/pbf", json={"rel_path": items[0]["rel_path"]})
        assert d.status_code == 200 and d.json()["deleted"] is True
        assert c.get("/api/pbf").json()["items"] == []
        # 删除不存在/非法 → 400
        assert c.request("DELETE", "/api/pbf", json={"rel_path": "pbf/nope.osm.pbf"}).status_code == 400


def test_endpoint_pbf_resolve_and_download(tmp_path, monkeypatch):
    """resolve 返回 extract 信息；download 落文件并（可选）切底图 —— 用打桩避免真联网/真切片。"""
    from fastapi.testclient import TestClient

    from travel.main import create_app

    monkeypatch.setattr("travel.api.city_lookup", lambda q: (30.57, 104.07))
    monkeypatch.setattr(
        "travel.api.resolve_extract",
        lambda lat, lng: {
            "id": "asia/china/sichuan",
            "name": "Sichuan",
            "bbox": [97.31, 26.04, 108.55, 34.33],
            "size": 999,
            "urls": {"pbf": "https://dl.example/asia/china/sichuan-latest.osm.pbf"},
        },
    )
    # 下载：写一份合法 PBF 到目标路径（免真联网）
    from pbf_fixture import mk_osm_pbf

    def fake_download(dest, url, progress=None):
        if progress:
            progress("下载…", 0.5)
        mk_osm_pbf(dest, (26.04, 97.31, 34.33, 108.55))

    monkeypatch.setattr("travel.api._http_download", fake_download)
    sliced = []
    monkeypatch.setattr(
        "travel.tilebuild.slice_low_and_high",
        lambda root, pbf, cells, profile="cycling", progress=None: sliced.append(cells) or (root, root),
    )

    with TestClient(create_app(tmp_path)) as c:
        info = c.post("/api/pbf/resolve", json={"query": "成都"}).json()
        assert info["region"]["id"] == "asia/china/sichuan"
        assert info["size_bytes"] == 999
        assert info["local_present"] is False

        jid = c.post("/api/pbf/download", json={"query": "成都", "slice": True}).json()["job_id"]
        import time

        st = None
        for _ in range(300):
            st = c.get(f"/api/pbf/job/{jid}").json()
            if st["state"] != "running":
                break
            time.sleep(0.02)
        assert st["state"] == "done"
        # 文件按 URL 层级落盘；下载后能被本地发现（resolve 变 local_present）
        saved = tmp_path / "pbf" / "dl.example" / "asia" / "china" / "sichuan-latest.osm.pbf"
        assert saved.exists()
        assert c.post("/api/pbf/resolve", json={"query": "成都"}).json()["local_present"] is True
        assert sliced  # 触发了切片（打桩）

        # 本地已覆盖 → 再次「下载」应 400（改用更新）
        assert c.post("/api/pbf/download", json={"query": "成都"}).status_code == 400

        # 「更新」：按已下载文件的 header bbox 重新解析来源，覆盖重下到同一路径
        overwritten = []

        def fake_download2(dest, url, progress=None):
            overwritten.append(str(dest))
            mk_osm_pbf(dest, (26.04, 97.31, 34.33, 108.55))  # 覆盖写

        monkeypatch.setattr("travel.api._http_download", fake_download2)
        rel = saved.relative_to(tmp_path).as_posix()
        jid2 = c.post("/api/pbf/update", json={"rel_path": rel}).json()["job_id"]
        st2 = None
        for _ in range(300):
            st2 = c.get(f"/api/pbf/job/{jid2}").json()
            if st2["state"] != "running":
                break
            time.sleep(0.02)
        assert st2["state"] == "done"
        assert overwritten and overwritten[0] == str(saved)  # 覆盖原文件，不是新建
        # 更新非法路径 → 400
        assert c.post("/api/pbf/update", json={"rel_path": "pbf/nope.osm.pbf"}).status_code == 400


def test_lifespan_clears_temp_on_startup(tmp_path):
    from fastapi.testclient import TestClient

    from travel.main import create_app

    d = tmp_path / "tmp" / "tiles_hi"
    d.mkdir(parents=True)
    (d / "30.0_103.5.pmtiles").write_bytes(b"stale")
    with TestClient(create_app(tmp_path)):
        assert not d.exists()  # 启动即清（兜崩溃遗留）