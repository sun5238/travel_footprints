"""无状态规划端点（草稿/已存在共用，不落库）：POST /planner/plan{,/alternatives,/profile}。

greenway_graph：S-R-E（tertiary 2.5km）vs S-G1-G2-E（cycleway 9km）双可选路径。
"""

from __future__ import annotations

import travel.geocode as gc

S = {"name": "S", "lat": 30.0, "lng": 100.0, "pos_kind": "exact"}
E = {"name": "E", "lat": 30.0, "lng": 100.03, "pos_kind": "exact"}

LINE = {"type": "LineString", "coordinates": [[100.0, 30.0], [100.015, 30.0], [100.03, 30.0]]}


def _count(client) -> int:
    return len(client.get("/api/routebooks").json())


def _km(data) -> list[float]:
    return [c["distance_km"] for c in data["candidates"]]


def test_route_plan_stateless_happy(client_with_graph):
    before = _count(client_with_graph)
    r = client_with_graph.post(
        "/api/planner/plan",
        json={"mode": "cycling", "points": [S, E]},
    )
    assert r.status_code == 200
    data = r.json()
    assert set(data) == {"line", "distance_km", "time_min"}
    assert data["line"]["type"] == "LineString"
    assert round(data["distance_km"], 1) == 2.5
    assert _count(client_with_graph) == before  # 不落库


def test_route_plan_stateless_alternatives(client_with_graph):
    r = client_with_graph.post(
        "/api/planner/alternatives?count=3",
        json={"mode": "cycling", "points": [S, E]},
    )
    assert r.status_code == 200
    assert _km(r.json())[:2] == [2.5, 9.0]


def test_route_plan_stateless_profile(client_with_graph, monkeypatch):
    # 在线高程在无网环境会超时 → 打桩为全 None（ele 缺失仍 200，total_km 由线长计算）
    async def fake_elev(points):
        return [None] * len(points)

    monkeypatch.setattr(gc, "fetch_elevations", fake_elev)
    r = client_with_graph.post("/api/planner/profile", json={"line": LINE})
    assert r.status_code == 200
    data = r.json()
    assert set(data) == {
        "profile", "climbs", "total_km", "ascent_m", "avg_slope_pct", "max_slope_pct", "difficulty",
        "quality",
        # 沿途关键点（主要街道 + 地标景点），供地图标注；见 store._key_landmarks_for
        "landmarks",
    }
    assert data["landmarks"] == []  # 本 fixture 的图没有路名、也没挂侧车 → 空列表（不是 None）
    assert data["total_km"] > 0
    assert data["profile"][0]["d_km"] == 0.0
    assert all(p["ele"] is None for p in data["profile"])  # 打桩 → 无高程


def test_route_plan_stateless_profile_dem(client_with_graph, data_root, monkeypatch):
    # 有本地 DEM 瓦片目录 → 走 DEM 分支（打桩样本：高程随经度上升 → 应检出 1 个爬坡单元）
    from travel import slope

    (data_root / "tmp" / "dem_cache").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(
        slope, "sample_avg", lambda lat, lng, dem_root, zooms=None, half=2: (lng - 100.0) * 10000.0
    )
    r = client_with_graph.post("/api/planner/profile", json={"line": LINE})
    assert r.status_code == 200
    data = r.json()
    assert data["ascent_m"] and data["ascent_m"] > 0
    assert data["climbs"], "DEM 分支应检出爬坡单元"
    assert set(data["climbs"][0]) == {
        "d0_km", "d1_km", "len_km", "asc_m", "avg_grade_pct", "max_grade_pct", "level",
    }


def test_route_plan_stateless_errors(client_with_graph):
    assert client_with_graph.post("/api/planner/plan", json={"points": [S]}).status_code == 400
    assert client_with_graph.post("/api/planner/profile", json={}).status_code == 400
    assert (
        client_with_graph.post(
            "/api/planner/alternatives?count=6", json={"points": [S, E]}
        ).status_code
        == 422
    )


def test_route_plan_stateless_no_graph(client):
    r = client.post("/api/planner/plan", json={"points": [S, E]})
    assert r.status_code == 400
    assert "无可用路网图" in r.json()["detail"]


# ---------- 环线 /planner/loop ----------

ANCHOR = {"name": "S", "lat": 30.0, "lng": 100.0, "pos_kind": "exact"}


def test_route_loop_no_waypoints_finds_ring(client_with_graph):
    r = client_with_graph.post("/api/planner/loop", json={"mode": "cycling", "anchor": ANCHOR})
    assert r.status_code == 200
    cands = r.json()["candidates"]
    assert cands, "S 在 greenway 环上应至少一条"
    c0 = cands[0]
    assert c0["line"]["coordinates"][0] == c0["line"]["coordinates"][-1]  # 闭合
    assert abs(c0["distance_km"] - 11.5) < 1.0


def test_route_loop_with_waypoints_closed_chain(client_with_graph):
    wp = {"name": "W", "lat": 30.0, "lng": 100.01, "pos_kind": "exact"}
    r = client_with_graph.post(
        "/api/planner/loop", json={"mode": "cycling", "anchor": ANCHOR, "waypoints": [wp]}
    )
    assert r.status_code == 200
    cands = r.json()["candidates"]
    assert len(cands) == 1
    coords = cands[0]["line"]["coordinates"]
    assert coords[0] == coords[-1]


def test_route_loop_errors(client_with_graph):
    # 锚点缺坐标
    bad = client_with_graph.post(
        "/api/planner/loop", json={"mode": "cycling", "anchor": {"name": "x", "pos_kind": "none"}}
    )
    assert bad.status_code == 400


def test_route_loop_no_graph(client):
    r = client.post("/api/planner/loop", json={"mode": "cycling", "anchor": ANCHOR})
    assert r.status_code == 400
    assert "无可用路网图" in r.json()["detail"]


def _square_enclosing_app(data_root):
    """方环小图 + TestClient：供"环绕中心"HTTP 测试（greenway 图共线，无面）。"""
    from fastapi.testclient import TestClient

    from travel.main import create_app
    from travel.routing import RouteEdge, RoutingGraph, haversine_km

    coords = {0: (30.00, 104.00), 1: (30.00, 104.02), 2: (30.02, 104.02), 3: (30.02, 104.00)}
    g = RoutingGraph()
    for nid, (lat, lng) in coords.items():
        g.add_node(nid, lat, lng)
    for i in range(4):
        a, b = i, (i + 1) % 4
        d = haversine_km(*coords[a], *coords[b]) * 1000.0
        g.add_edge(a, RouteEdge(b, d, "residential"))
        g.add_edge(b, RouteEdge(a, d, "residential"))
    return TestClient(create_app(data_root, routing_graph=g))


def test_route_loop_with_center_encloses(data_root):
    """带 center：收出包围该中心点的最小环（起终点在环节点上）。"""
    client = _square_enclosing_app(data_root)
    r = client.post(
        "/api/planner/loop",
        json={
            "mode": "driving",
            "anchor": {"lat": 30.02, "lng": 104.02, "pos_kind": "exact"},
            "center": {"lat": 30.01, "lng": 104.01, "pos_kind": "exact"},
        },
    )
    assert r.status_code == 200
    cands = r.json()["candidates"]
    assert cands, "中心在方环内应收出该环"
    c0 = cands[0]
    assert c0["line"]["coordinates"][0] == c0["line"]["coordinates"][-1]  # 闭合
    assert abs(c0["distance_km"] - 8.3) < 0.8


def test_route_loop_with_center_outside_empty(data_root):
    """center 不在任何环内 → 无包围面 → 200 + 空候选。"""
    client = _square_enclosing_app(data_root)
    r = client.post(
        "/api/planner/loop",
        json={
            "mode": "driving",
            "anchor": {"lat": 30.02, "lng": 104.02, "pos_kind": "exact"},
            "center": {"lat": 30.5, "lng": 104.5, "pos_kind": "exact"},
        },
    )
    assert r.status_code == 200
    assert r.json()["candidates"] == []