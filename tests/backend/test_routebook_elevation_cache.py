"""DEM 单源化后的海拔快照闭环（ADR-0009 决策 4/5）。

- 剖面/坡度采样读 `tmp/dem_cache`（与 /api/dem 代理同一份 LRU 缓存），不再读已移除的 raw。
- 保存路径只读缓存、绝不联网 → 有缓存瓦片就落 stats.elevation。
- 查看端点：快照优先；缺快照则本地缓存 → 在线兜底，算完写穿回 stats_json。
"""

from __future__ import annotations

import io
import json
from pathlib import Path

from PIL import Image

from travel import dem
from travel.terrain import tile_range

S = {"name": "S", "lat": 30.0, "lng": 100.0, "pos_kind": "exact"}
E = {"name": "E", "lat": 30.0, "lng": 100.03, "pos_kind": "exact"}
LINE = json.dumps({"type": "LineString", "coordinates": [[100.0, 30.0], [100.03, 30.0]]})
# 覆盖整条线的 bbox（s,w,n,e）
BBOX = (29.9, 99.9, 30.1, 100.1)


def _terrarium_png(elev: float = 800.0, size: int = 256) -> bytes:
    """单一高程 → terrarium PNG（r=高 8 位、g=低 8 位、b=0）。"""
    v = int(round(elev + 32768))
    img = Image.new("RGB", (size, size), ((v >> 8) & 0xFF, v & 0xFF, 0))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def _seed_dem(data_root: Path, *, z: int = 11, elev: float = 800.0) -> None:
    """把 bbox 覆盖的 z 瓦片写进 dem_cache（模拟编辑器打开路书时的走廊预热）。"""
    s, w, n, e = BBOX
    x0, x1, y0, y1 = tile_range(s, w, n, e, z)
    for x in range(x0, x1 + 1):
        for y in range(y0, y1 + 1):
            p = dem.cache_dir(data_root) / str(z) / str(x) / f"{y}.png"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(_terrarium_png(elev))


def _create(client, **extra):
    payload = {"name": "x", "mode": "driving", "points": [S, E]}
    payload.update(extra)
    return client.post("/api/routebooks", json=payload).json()


def test_save_snapshot_reads_dem_cache(client, data_root):
    """保存时本地缓存有瓦片 → 剖面随快照落库（不再因 raw 层缺失而丢）。"""
    book = _create(client)
    _seed_dem(data_root)
    resp = client.patch(
        f"/api/routebooks/{book['id']}",
        json={"geometry_json": LINE, "geometry_source": "engine", "mileage_km": 3.0},
    )
    assert resp.status_code == 200
    stats = resp.json()["stats"]
    assert stats.get("elevation"), "有 dem_cache 瓦片 → elevation 应落库"
    assert all(p["ele"] is not None for p in stats["elevation"]["profile"])
    assert abs(stats["elevation"]["profile"][0]["ele"] - 800.0) < 1.0  # 平瓦片 → 高程恒 800


def test_elevation_endpoint_prefers_snapshot(client, data_root):
    """端点优先吃库内快照（与保存的那份一致），不必重算。"""
    book = _create(client)
    _seed_dem(data_root, elev=1234.0)
    saved = client.patch(
        f"/api/routebooks/{book['id']}",
        json={"geometry_json": LINE, "geometry_source": "engine"},
    ).json()["stats"]["elevation"]

    got = client.get(f"/api/routebooks/{book['id']}/elevation-profile").json()
    assert got == saved


def test_elevation_endpoint_backfills_stats(client, monkeypatch):
    """无本地缓存 → 在线兜底算出后写穿进 stats（下次列表/详情零请求秒出）。"""
    book = _create(client)

    async def fake_elev(points):
        return [1500.0] * len(points)

    monkeypatch.setattr("travel.geocode.fetch_elevations", fake_elev)
    # 先存几何（本地无缓存 → 快照无 elevation）
    patched = client.patch(
        f"/api/routebooks/{book['id']}",
        json={"geometry_json": LINE, "geometry_source": "engine"},
    ).json()
    assert not patched["stats"].get("elevation")

    prof = client.get(f"/api/routebooks/{book['id']}/elevation-profile").json()
    assert any(p["ele"] is not None for p in prof["profile"])

    # 写穿：列表/详情里现在带 elevation 了
    listed = [b for b in client.get("/api/routebooks").json() if b["id"] == book["id"]][0]
    assert listed["stats"].get("elevation"), "在线算出的剖面应写穿回 stats"
    # 再次请求走快照（同值）
    assert client.get(f"/api/routebooks/{book['id']}/elevation-profile").json() == listed["stats"]["elevation"]


def test_partial_cache_falls_back_to_online(client, data_root, monkeypatch):
    """稀疏缓存只盖住一段 → 本地剖面覆盖率不足，应回落在线，而不是把半截剖面落库。

    （LRU 缓存天生只存看过的瓦片；旧实现用 `any(ele is not None)` 会误收半截剖面。）
    """
    book = _create(client)
    # 只放一个 z11 瓦片（盖住线的东端一点点），远不足以覆盖整条线
    x, y = tile_range(30.0, 100.02, 30.0, 100.02, 11)[0], tile_range(30.0, 100.02, 30.0, 100.02, 11)[2]
    p = dem.cache_dir(data_root) / "11" / str(x) / f"{y}.png"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(_terrarium_png(900.0))

    async def fake_elev(points):
        return [1200.0] * len(points)

    monkeypatch.setattr("travel.geocode.fetch_elevations", fake_elev)
    saved = client.patch(
        f"/api/routebooks/{book['id']}",
        json={"geometry_json": LINE, "geometry_source": "engine"},
    ).json()
    # 保存路径绝不联网 → 覆盖率不足 → 不落库
    assert not saved["stats"].get("elevation")

    prof = client.get(f"/api/routebooks/{book['id']}/elevation-profile").json()
    cov = sum(1 for p in prof["profile"] if p["ele"] is not None) / len(prof["profile"])
    assert cov == 1.0, "应回落在线拿到完整剖面"
    assert abs(prof["profile"][0]["ele"] - 1200.0) < 1.0


def test_route_slope_reads_dem_cache(client, data_root):
    """坡度着色端点改读 dem_cache：有缓存 → 200 且出 grade（旧实现会因缺 raw 直接 400）。"""
    _seed_dem(data_root, elev=1000.0)
    r = client.post("/api/planner/route-slope", json={"line": json.loads(LINE)})
    assert r.status_code == 200
    segs = r.json()["segments"]
    assert segs and any(s["grade"] is not None for s in segs)
    assert all(s["grade"] == 0.0 for s in segs if s["grade"] is not None)  # 平瓦片 → 坡度为 0


def test_route_slope_no_dem_is_graceful(client):
    """无缓存 → 200 且各段 grade=None（前端按灰处理），不再 400。"""
    r = client.post("/api/planner/route-slope", json={"line": json.loads(LINE)})
    assert r.status_code == 200
    assert all(s["grade"] is None for s in r.json()["segments"])