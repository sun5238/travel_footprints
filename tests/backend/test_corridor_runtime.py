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

    def fake_multi(pbfs, bbox=None, workdir=None):
        built["n"] += 1
        return _far_graph()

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
    monkeypatch.setattr(packbuild, "build_graph_subprocess", lambda *a, **k: built.__setitem__("n", built["n"] + 1) or _far_graph())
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

def test_single_anchor_loop_builds_loop_corridor(data_root: Path, monkeypatch):
    """单锚点环线（无途经点）此前会回退当前图；现应按环线外接框建走廊图。"""
    calls = {}
    monkeypatch.setattr(pbfstore, "covers", lambda *a, **k: [Path("/fake/x.osm.pbf")])

    def fake_multi(pbfs, bbox=None, workdir=None):
        calls["bbox"] = bbox
        return _far_graph()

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
