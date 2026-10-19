"""Pi: 质量评分的 HTTP 缝合（/planner/profile 带 quality + /routebooks/{id}/quality）。"""

from __future__ import annotations

from travel.poi_sidecar import PoiSidecar, build_grid

# 沿 greenway_graph 的真实边（节点 0→1→2），否则相邻坐标反查不到边、无可用维度。
LINE = {"type": "LineString", "coordinates": [[100.0, 30.0], [100.015, 30.0], [100.03, 30.0]]}
S = {"name": "S", "lat": 30.0, "lng": 100.0, "pos_kind": "exact"}
E = {"name": "E", "lat": 30.0, "lng": 100.03, "pos_kind": "exact"}


def test_planner_profile_includes_quality(client_with_graph):
    r = client_with_graph.post("/api/planner/profile", json={"line": LINE})
    assert r.status_code == 200
    q = r.json()["quality"]
    assert q["stars"] is not None and 1 <= q["stars"] <= 5
    # 无侧车 → 风景维剔除；greenway_graph 边无 surface/safety → ①②剔除（降级不报错）
    assert q["dimensions"]["scenery"]["available"] is False
    assert q["confidence"] < 1.0


def test_routebook_quality_endpoint(client_with_graph):
    created = client_with_graph.post("/api/routebooks", json={"name": "q", "points": [S, E]})
    bid = created.json()["id"]
    client_with_graph.post(f"/api/routebooks/{bid}/recalc")
    r = client_with_graph.get(f"/api/routebooks/{bid}/quality")
    assert r.status_code == 200
    assert 1 <= r.json()["stars"] <= 5


def test_routebook_quality_missing_is_400(client_with_graph):
    assert client_with_graph.get("/api/routebooks/999999/quality").status_code == 400


def test_sidecar_enables_scenery_dimension(client_with_graph):
    """侧车随图走：直接挂到 Archive 上（模拟"建图时一起抽出来"），风景维度即应生效。"""
    feats = [{"g": "scenery", "k": "area", "cat": "park",
              "c": [[99.99, 29.99], [100.04, 29.99], [100.04, 30.01], [99.99, 30.01], [99.99, 29.99]]}]
    client_with_graph.app.state.archive._poi_sidecar = PoiSidecar({
        "v": 1, "bbox": [29.0, 99.0, 31.0, 101.0], "cell_deg": 0.05,
        "grid": build_grid(feats, 0.05), "features": feats,
    })
    r = client_with_graph.post("/api/planner/profile", json={"line": LINE})
    q = r.json()["quality"]
    assert q["dimensions"]["scenery"]["available"] is True
    assert q["dimensions"]["scenery"]["score"] > 0


def test_profile_landmarks_from_route_names_and_sidecar(client_with_graph):
    """沿途关键点走真实端点：路名来自**图边**，景点来自**侧车**，两者都挂在同一条 corridor 上。

    这同时守住那条易错的顺序——`_key_landmarks_for` 必须自己先 `_ensure_graph`，
    否则 `_poi()` 可能还是上一条走廊的侧车。
    """
    from travel.routing import RouteEdge, RoutingGraph

    archive = client_with_graph.app.state.archive
    # 换上一张**带路名**的小图（点与 LINE 一致，故 _ensure_graph 会直接命中缓存、不重建）。
    # 注意别去改 g.adj[...] 拿到的边：_EdgeSeq 每次迭代都新建 RouteEdge，改它改不到图。
    g = RoutingGraph()
    for nid, (lat, lng) in enumerate([(30.0, 100.0), (30.0, 100.015), (30.0, 100.03)]):
        g.add_node(nid, lat, lng)
    for a, b in ((0, 1), (1, 2)):
        g.add_edge(a, RouteEdge(b, 1250.0, "tertiary", name="人民南路"))
        g.add_edge(b, RouteEdge(a, 1250.0, "tertiary", name="人民南路"))
    archive._routing_graph = g

    feats = [{"g": "scenery", "k": "point", "cat": "attraction", "n": "望江楼",
              "c": [100.0, 30.0]}]
    archive._poi_sidecar = PoiSidecar({
        "v": 1, "bbox": [29.0, 99.0, 31.0, 101.0], "cell_deg": 0.05,
        "grid": build_grid(feats, 0.05), "features": feats,
    })
    r = client_with_graph.post("/api/planner/profile", json={"line": LINE})
    lms = r.json()["landmarks"]
    assert [k["kind"] for k in lms] == ["road", "spot"]  # 街道（骨架）在前，景点在后
    assert lms[0]["name"] == "人民南路" and lms[0]["category"] == "tertiary"
    assert lms[1]["name"] == "望江楼" and lms[1]["category"] == "attraction"
    assert all(isinstance(k["lat"], float) and isinstance(k["lng"], float) for k in lms)