"""Pi: 运行期走廊接入（Archive._graph_for_points / _ensure_corridor_graph）。"""

from __future__ import annotations

from pathlib import Path

from travel import packbuild, pbfstore
from travel.routing import RouteEdge, RoutingGraph, graph_bbox
from travel.store import Archive, _covers_bbox, _pts_bbox


def _city_graph() -> RoutingGraph:
    g = RoutingGraph()
    g.add_node(1, 30.0, 100.0)
    g.add_node(2, 30.0, 100.01)
    g.add_edge(1, RouteEdge(2, 1000.0, "cycleway"))
    g.add_edge(2, RouteEdge(1, 1000.0, "cycleway"))
    return g


def _far_graph() -> RoutingGraph:
    # 覆盖 test 用的"广州方向"起终点（23.1..23.2, 113.3..113.4），使缓存能命中
    g = RoutingGraph()
    g.add_node(10, 23.1, 113.3)
    g.add_node(11, 23.2, 113.4)
    g.add_edge(10, RouteEdge(11, 1000.0, "cycleway"))
    g.add_edge(11, RouteEdge(10, 1000.0, "cycleway"))
    return g


def test_bbox_helpers():
    assert _pts_bbox([(30.0, 100.0), (30.1, 100.2)]) == (30.0, 100.0, 30.1, 100.2)
    assert _covers_bbox((30.0, 100.0, 31.0, 101.0), (30.2, 100.2, 30.5, 100.5)) is True
    assert _covers_bbox((30.0, 100.0, 31.0, 101.0), (29.9, 100.2, 30.5, 100.5)) is False


def test_graph_bbox_is_cached():
    g = _city_graph()
    assert graph_bbox(g) == (30.0, 100.0, 30.0, 100.01)
    assert graph_bbox(g) is graph_bbox(g)  # 缓存（同一对象）


def test_covered_points_use_current_graph_no_build(data_root: Path, monkeypatch):
    calls = {"n": 0}
    monkeypatch.setattr(pbfstore, "covers", lambda *a, **k: calls.__setitem__("n", calls["n"] + 1) or [])
    archive = Archive(data_root, routing_graph=_city_graph())
    try:
        pts = [{"lat": 30.0, "lng": 100.0}, {"lat": 30.0, "lng": 100.01}]  # 落在当前图内
        got = archive._graph_for_points(pts, "cycling")
        assert got is archive._routing_graph
        assert calls["n"] == 0  # 覆盖 → 不找 PBF、不建图
    finally:
        archive.close()


def test_uncovered_without_local_pbf_falls_back(data_root: Path, monkeypatch):
    monkeypatch.setattr(pbfstore, "covers", lambda *a, **k: [])  # 无本地 PBF
    archive = Archive(data_root, routing_graph=_city_graph())
    try:
        pts = [{"lat": 23.1, "lng": 113.3}, {"lat": 23.2, "lng": 113.4}]  # 远离当前图
        got = archive._graph_for_points(pts, "cycling")
        assert got is archive._routing_graph  # 建不出 → 回退当前包，不崩
    finally:
        archive.close()


def test_uncovered_builds_corridor_in_memory_no_persist(data_root: Path, monkeypatch):
    """起终点不在当前图内 → 建**内存**走廊图；不落盘；同一 Archive 内复用（靠 _routing_graph）。"""
    built = {"n": 0}
    monkeypatch.setattr(pbfstore, "covers", lambda *a, **k: [Path("/fake/x.osm.pbf")])

    def fake_multi(pbfs, bbox=None, workdir=None, **kwargs):
        built["n"] += 1
        return _far_graph(), None

    monkeypatch.setattr(packbuild, "build_graph_subprocess", fake_multi)
    archive = Archive(data_root, routing_graph=_city_graph())
    try:
        pts = [{"lat": 23.1, "lng": 113.3}, {"lat": 23.2, "lng": 113.4}]
        got = archive._graph_for_points(pts, "cycling")
        assert built["n"] >= 1
        assert got is not None and 10 in got.nodes  # 用的是新建的走廊图
        assert not (data_root / "regions" / "chengdu" / "corridor.json").exists()  # 不落盘
        # 同 Archive 再取 → 已缓存为 _routing_graph，且覆盖查询框 → 不再建
        built["n"] = 0
        got2 = archive._graph_for_points(pts, "cycling")
        assert built["n"] == 0 and got2 is got
    finally:
        archive.close()


def test_uncovered_rebuilds_after_release(data_root: Path, monkeypatch):
    """释放后再取 → 重新建（进程内不落盘，无跨会话缓存）。"""
    built = {"n": 0}
    monkeypatch.setattr(pbfstore, "covers", lambda *a, **k: [Path("/fake/x.osm.pbf")])
    monkeypatch.setattr(packbuild, "build_graph_subprocess", lambda *a, **k: built.__setitem__("n", built["n"] + 1) or (_far_graph(), None))
    archive = Archive(data_root, routing_graph=_city_graph())
    try:
        pts = [{"lat": 23.1, "lng": 113.3}, {"lat": 23.2, "lng": 113.4}]
        archive._graph_for_points(pts, "cycling")
        first = built["n"]
        archive.release_routing_graph()
        archive._graph_for_points(pts, "cycling")
        assert built["n"] > first  # 释放后必须重建
    finally:
        archive.close()

def test_adopt_corridor_replaces_graph_sidecar_and_shape_together(data_root: Path):
    """图 / POI 侧车 / 走廊几何必须**一起**换：建图失败时保留原来那一组，绝不拆开。

    拆开的后果：新图配旧侧车 → 给出一条与该图不符的风景分；新图配旧走廊几何 →
    下一次缓存判定按错误的覆盖范围命中，取回一张不连通的图（既不报错、也无从察觉）。
    """
    from travel.poi_sidecar import PoiSidecar

    old_poi = PoiSidecar({"features": []})
    old_shape = {"points": [[23.1, 113.3], [23.2, 113.4]], "buffer_km": 15.0}
    archive = Archive(data_root, routing_graph=_city_graph())
    archive._poi_sidecar = old_poi
    archive._corridor_shape = old_shape
    try:
        new_shape = {"points": [[30.0, 100.0], [30.1, 100.1]], "buffer_km": 20.0}
        archive._adopt_corridor((_far_graph(), None, new_shape))  # 新建成功，但没抽出侧车
        assert archive._poi_sidecar is None      # 旧侧车跟着旧图一起走
        assert archive._corridor_shape is new_shape
        assert archive._routing_graph is not None and 10 in archive._routing_graph.nodes

        archive._poi_sidecar = old_poi
        before = archive._routing_graph
        assert archive._adopt_corridor(None) is before  # 建不出 → 原组保留
        assert archive._poi_sidecar is old_poi
        assert archive._corridor_shape is new_shape
    finally:
        archive.close()


def test_release_clears_graph_and_sidecar_together(data_root: Path):
    """离开编辑器释放时必须两个一起清：孤儿侧车既没有配套的图，又会在常驻进程里占着。"""
    from travel.poi_sidecar import PoiSidecar

    archive = Archive(data_root, routing_graph=_city_graph())
    archive._poi_sidecar = PoiSidecar({"features": []})
    try:
        archive.release_routing_graph()
        assert archive._routing_graph is None
        assert archive._poi_sidecar is None
    finally:
        archive.close()


def test_corridor_hit_rejects_points_outside_the_band(data_root: Path):
    """带裁回归：走廊是**带状**的，外接矩形的角上没有路，不能凭 bbox 判"已覆盖"。

    实测故障：先规划 成都→都江堰（斜向大走廊），紧接着规划 天府广场→龙泉驿——两点都
    落在前者的 bbox 内、却都在带外，于是被判"已覆盖"，取回一张不连通的图，引擎算不出路
    → 静默退化成两点直线（21.8km、time_min=0，从响应上很难看出错）。
    """
    from travel.corridor import line_corridor

    # 一张"节点框很大"的图：模拟带状裁出来的图——节点 bbox 仍是外接矩形
    g = RoutingGraph()
    g.add_node(1, 30.2, 103.3)
    g.add_node(2, 31.4, 104.5)
    g.add_edge(1, RouteEdge(2, 1000.0, "tertiary"))
    g.add_edge(2, RouteEdge(1, 1000.0, "tertiary"))

    archive = Archive(data_root, routing_graph=g)
    # 产出这张图的走廊：一条从东北到西南的斜带（buffer 15km）
    archive._corridor_shape = line_corridor([(30.99, 103.61), (30.51, 104.09)], 15.0)
    try:
        # 矩形东北角：在 bbox 内，但离带子约 58km —— 旧判据会误判成"已覆盖"
        corner = [{"lat": 31.10, "lng": 104.20}, {"lat": 31.12, "lng": 104.22}]
        assert _covers_bbox(graph_bbox(g), _pts_bbox([(31.10, 104.20), (31.12, 104.22)]))
        assert archive.graph_ready_for(corner) is False

        # 带子上的两点：真的覆盖，仍应命中（别把修复做成"永远不命中"）
        on_band = [{"lat": 30.99, "lng": 103.61}, {"lat": 30.75, "lng": 103.85}]
        assert archive.graph_ready_for(on_band) is True
    finally:
        archive.close()


def test_single_anchor_loop_builds_loop_corridor(data_root: Path, monkeypatch):
    """单锚点环线（无途经点）此前会回退当前图；现应按环线外接框建走廊图。"""
    calls = {}
    monkeypatch.setattr(pbfstore, "covers", lambda *a, **k: [Path("/fake/x.osm.pbf")])

    def fake_multi(pbfs, bbox=None, workdir=None, **kwargs):
        calls["bbox"] = bbox
        return _far_graph(), None

    monkeypatch.setattr(packbuild, "build_graph_subprocess", fake_multi)
    archive = Archive(data_root, routing_graph=_city_graph())
    try:
        loop = {"anchor": (23.1, 113.3), "center": None, "mode": "cycling",
                "radius_km": 25.0, "min_perimeter_km": 10.0, "max_perimeter_km": 160.0,
                "max_candidates": 4}
        got = archive._graph_for_points([], "cycling", loop=loop)
        assert "bbox" in calls, "应触发建图"
        # loop_bbox(anchor, 25km) 的 pyrosm 口径 bbox
        w, s, e, n = calls["bbox"]
        assert abs(s - 23.1) < 1 and abs(n - 23.1) < 1
        assert got is not None and 10 in got.nodes
    finally:
        archive.close()
