"""Pi: 走廊包几何 + 有界收敛（纯函数 + 注入假 build/plan）。"""

from __future__ import annotations

from travel.corridor import (
    adaptive_corridor,
    buffer_km_for,
    corridor_bbox,
    near_edge,
    should_widen,
    straight_distance_km,
)
from travel.routing import RoutingGraph

CD = (30.6, 104.0)   # 成都
YA = (30.0, 103.0)   # 雅安方向


def test_straight_distance_and_buffer():
    assert straight_distance_km([CD]) == 0.0
    d = straight_distance_km([CD, YA])
    assert d > 50  # 粗略
    # 短途 → 取下限；长途 → 按比例
    assert buffer_km_for([CD, (30.61, 104.01)]) == 15.0
    assert buffer_km_for([CD, YA]) == 0.25 * d


def test_corridor_bbox_contains_and_expands():
    s, w, n, e = corridor_bbox([CD, YA], 15.0)
    assert s < YA[0] and n > CD[0] and w < YA[1] and e > CD[1]
    # buffer 越大框越大
    s2, w2, n2, e2 = corridor_bbox([CD, YA], 40.0)
    assert s2 <= s and n2 >= n and w2 <= w and e2 >= e


def test_near_edge_and_should_widen():
    bbox = corridor_bbox([CD, YA], 15.0)
    s, w, n, e = bbox
    assert near_edge(s, (w + e) / 2, bbox) is True        # 贴下边
    assert near_edge((s + n) / 2, (w + e) / 2, bbox) is False  # 居中
    # 规划失败 → 要扩
    assert should_widen([], bbox, planned_ok=False) is True
    # 落点贴边 → 要扩
    assert should_widen([(s, (w + e) / 2)], bbox) is True
    # 落点居中且成功 → 不扩
    assert should_widen([((s + n) / 2, (w + e) / 2)], bbox) is False


def _g() -> RoutingGraph:
    g = RoutingGraph()
    g.add_node(1, 30.0, 100.0)
    return g


def test_adaptive_corridor_converges_immediately():
    calls: list[tuple] = []

    def build(bbox):
        calls.append(bbox)
        return _g()

    def plan(graph):
        s, w, n, e = calls[-1]
        return True, [((s + n) / 2, (w + e) / 2)]  # 居中 → 不扩

    graph, bbox, marker = adaptive_corridor([CD, YA], build, plan)
    assert marker == "ok"
    assert len(calls) == 1


def test_adaptive_corridor_widens_then_marks_limited():
    calls: list[tuple] = []

    def build(bbox):
        calls.append(bbox)
        return _g()

    def plan(graph):
        s, w, n, e = calls[-1]
        return True, [(s, (w + e) / 2)]  # 永远贴边 → 每轮都要扩

    graph, bbox, marker = adaptive_corridor([CD, YA], build, plan, max_rounds=3)
    assert marker == "corridor-limited"
    assert len(calls) == 3
    # buffer 每轮翻倍 → 框逐轮变大
    a = calls[0]
    b = calls[-1]
    assert (b[2] - b[0]) > (a[2] - a[0])


def test_adaptive_corridor_failure_widens_then_succeeds():
    state = {"n": 0}

    def build(bbox):
        state["n"] += 1
        return _g()

    def plan(graph):
        # 首轮失败，之后成功且居中
        if state["n"] == 1:
            return False, []
        s, w, n, e = corridor_bbox([CD, YA], 999)  # 占位，实际用 bbox 无关
        return True, [(30.3, 103.5)]

    graph, bbox, marker = adaptive_corridor([CD, YA], build, plan)
    assert marker == "ok"
    assert state["n"] == 2