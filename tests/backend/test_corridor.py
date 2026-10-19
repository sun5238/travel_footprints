"""Pi: 走廊包几何 + 有界收敛（纯函数 + 注入假 build/plan）。"""

from __future__ import annotations

from travel.corridor import (
    adaptive_corridor,
    buffer_from_bbox,
    buffer_km_for,
    corridor_bbox,
    line_corridor,
    loop_bbox,
    loop_corridor,
    near_edge,
    radius_from_bbox,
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


def test_bbox_buffer_roundtrip():
    """`buffer_from_bbox` / `radius_from_bbox` 必须是 corridor_bbox / loop_bbox 的**精确逆**：
    收敛循环只把框交给 build 回调，带状裁剪要靠它把 buffer 反解回来——反解偏差会直接让
    多边形与走廊框错位（要么切掉路网，要么白裁）。"""
    for pts, buf in ([[CD, YA], 15.0], [[CD, YA], 40.0], [[CD], 15.0], [[CD, (30.61, 104.01)], 15.0]):
        assert abs(buffer_from_bbox(pts, corridor_bbox(pts, buf)) - buf) < 1e-9
    for rad in (5.0, 25.0, 160.0):
        assert abs(radius_from_bbox(loop_bbox(CD, rad)) - rad) < 1e-9


def test_corridor_descriptors_are_plain_data():
    """几何描述要能直接进 spec.json（JSON 可序列化）；buffer 运算留给建图子进程。"""
    import json

    line = line_corridor([CD, YA], 15.0)
    assert line == {"points": [[CD[0], CD[1]], [YA[0], YA[1]]], "buffer_km": 15.0}
    assert json.loads(json.dumps(line)) == line
    loop = loop_corridor(CD, 25.0)
    assert loop == {"anchor": [CD[0], CD[1]], "radius_km": 25.0}
    assert json.loads(json.dumps(loop)) == loop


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