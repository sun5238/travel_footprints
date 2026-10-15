"""tileserver：PMTiles header 解析 + 多区域并集路由（不依赖 tilemaker，用微 fixture）。

fixture 由 ``pmtiles.writer.Writer`` 造：**乱序写** tile（降序）以触发 ``clustered=False``，
与 tilemaker 真实产物一致（手写读取器只接受非 clustered）。
"""

from __future__ import annotations

import pytest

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


def test_endpoint_plan_local_pbf_present(tmp_path, monkeypatch):
    client, Q = _client_with_legacy(tmp_path, bounds=(25.0, 100.0, 35.0, 110.0))
    # 打桩索引：解析出四川 extract
    monkeypatch.setattr(
        "travel.api.resolve_extract",
        lambda lat, lng: {"urls": {"pbf": "https://x/asia/china/sichuan-latest.osm.pbf"}, "size": 12345},
    )
    (tmp_path / "pbf" / "x" / "asia" / "china").mkdir(parents=True, exist_ok=True)
    (tmp_path / "pbf" / "x" / "asia" / "china" / "sichuan-latest.osm.pbf").write_bytes(b"pbf")
    with client as c:
        body = c.post("/api/tiles/plan", json={"bbox": [30.0, 103.5, 30.5, 104.0]}).json()
        assert body["covered"] is True  # 落在 legacy 覆盖内
        assert body["pbf_present"] is True
        assert set(body["cells"]) == {"30.0_103.5", "30.0_104.0", "30.5_103.5", "30.5_104.0"}
        assert body["est_bytes"] == 12345


def test_endpoint_plan_null_bbox(tmp_path):
    client, Q = _client_with_legacy(tmp_path)
    with client as c:
        body = c.post("/api/tiles/plan", json={"bbox": None}).json()
        assert body == {
            "covered": True, "pbf_present": True, "covered_by_existing_pbf": True,
            "pbf_url": None, "est_bytes": None, "cells": [],
        }


def test_endpoint_ensure_needs_download(tmp_path, monkeypatch):
    """缺本地 PBF 且 allow_download=false → 任务终止为 needs_download（不联网）。"""
    from fastapi.testclient import TestClient

    from travel.main import create_app

    monkeypatch.setattr(
        "travel.api.resolve_extract",
        lambda lat, lng: {"urls": {"pbf": "https://x/asia/china/sichuan-latest.osm.pbf"}},
    )
    called = []
    monkeypatch.setattr("travel.api._http_download", lambda *a, **k: called.append(a))
    client = TestClient(create_app(tmp_path))
    with client as c:
        jid = c.post("/api/tiles/ensure", json={"bbox": [30.0, 103.5, 30.5, 104.0]}).json()["job_id"]
        st = None
        for _ in range(200):
            st = c.get(f"/api/tiles/ensure/{jid}").json()
            if st["state"] != "running":
                break
            import time

            time.sleep(0.01)
        assert st["state"] == "needs_download"
        assert st["pbf_url"].endswith("sichuan-latest.osm.pbf")
    assert called == []  # 绝不自动下载


def test_lifespan_clears_temp_on_startup(tmp_path):
    from fastapi.testclient import TestClient

    from travel.main import create_app

    d = tmp_path / "tmp" / "tiles_hi"
    d.mkdir(parents=True)
    (d / "30.0_103.5.pmtiles").write_bytes(b"stale")
    with TestClient(create_app(tmp_path)):
        assert not d.exists()  # 启动即清（兜崩溃遗留）