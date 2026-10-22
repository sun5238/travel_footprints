"""Pi: 骑行路线质量评分（纯函数：按码加权 / 风景 / 连续 / 合成 / 端到端）。"""

from __future__ import annotations

from travel.poi_sidecar import PoiSidecar, build_grid
from travel.quality import (
    combine,
    edges_along_route,
    score_by_code,
    score_comfort,
    score_route,
    score_scenery,
)
from travel.routing import RouteEdge, RoutingGraph

COORDS = [[104.0, 30.0], [104.01, 30.0]]


def _graph(*edges) -> RoutingGraph:
    g = RoutingGraph()
    g.add_node(1, 30.0, 104.0)
    g.add_node(2, 30.0, 104.01)
    g.add_node(3, 30.0, 104.02)
    for e in edges:
        g.add_edge(e[0], e[1])
    return g


def _sidecar(features: list[dict]) -> PoiSidecar:
    return PoiSidecar({
        "v": 1, "bbox": [29.0, 103.0, 31.0, 105.0], "cell_deg": 0.05,
        "grid": build_grid(features, 0.05), "features": features,
    })


def _area(cat: str, group: str, w=103.9, s=29.9, e=104.1, n=30.1) -> dict:
    return {"g": group, "k": "area", "cat": cat,
            "c": [[w, s], [e, s], [e, n], [w, n], [w, s]]}


# ---------- ① / ② ----------

def test_edges_along_route_maps_coords_to_edges():
    g = _graph((1, RouteEdge(2, 1000.0, "cycleway", surface=5, safety=5)),
               (2, RouteEdge(1, 1000.0, "cycleway", surface=5, safety=5)))
    edges = edges_along_route(g, COORDS)
    assert len(edges) == 1 and edges[0][0].category == "cycleway"


def test_score_by_code_weighted_and_unknown_none():
    e5 = RouteEdge(2, 1000.0, "cycleway", surface=5, safety=5)
    e1 = RouteEdge(3, 1000.0, "primary", surface=1, safety=1)
    score, detail = score_by_code([(e5, 1000.0), (e1, 1000.0)], "safety")
    assert score == 3.0
    assert detail["known_km"] == 2.0
    # 全未知 → None
    unknown = RouteEdge(2, 1000.0, "cycleway")  # surface/safety 默认 0
    assert score_by_code([(unknown, 1000.0)], "surface")[0] is None


# ---------- ③ 风景与环境 ----------

def test_scenery_no_sidecar_or_uncovered_is_none():
    assert score_scenery(COORDS, None)[0] is None
    far = _sidecar([])
    far.bbox = (40.0, 110.0, 41.0, 111.0)
    assert score_scenery(COORDS, far)[0] is None


def test_scenery_green_route_scores_high():
    sc = _sidecar([_area("park", "scenery")])
    score, detail = score_scenery(COORDS, sc)
    assert detail["green_ratio"] == 1.0
    assert score is not None and score > 2.0


def test_scenery_negative_area_lowers_score():
    green = _sidecar([_area("park", "scenery")])
    with_neg = _sidecar([_area("park", "scenery"), _area("industrial", "negative")])
    s_green = score_scenery(COORDS, green)[0]
    s_neg = score_scenery(COORDS, with_neg)[0]
    assert s_neg < s_green
    assert score_scenery(COORDS, with_neg)[1]["negative_ratio"] == 1.0


def test_scenery_viewpoint_metric_is_density_independent(monkeypatch):
    """观景点口径 = "**独立观景点个数** / km"，不能随采样密度变。

    旧口径是"落在观景点 100m 内的**采样点数** / km"，采样越密值越大——实测真实路线上
    30m→150m 时从 0.270 掉到 0.067（4 倍），根本不是路线的客观属性。这条用例把它钉死：
    一条 1.1km 的线上放了 2 个观景点，无论步长 30m 还是 300m，都该数出 2 个。
    """
    from travel import quality as q

    # COORDS 长约 1.1km（104.0 → 104.01，30°N）；两个观景点分别在起点附近与中点附近
    sc = _sidecar([
        {"g": "scenery", "k": "point", "cat": "viewpoint", "n": "观景台A", "c": [104.0005, 30.0]},
        {"g": "scenery", "k": "point", "cat": "viewpoint", "n": "观景台B", "c": [104.005, 30.0]},
        # 离路线 0.1° ≈ 11km，远超 100m 阈值 → 不计
        {"g": "scenery", "k": "point", "cat": "viewpoint", "n": "远处的塔", "c": [104.005, 30.1]},
    ])
    got = []
    for step in (20.0, 30.0, 60.0, 150.0, 300.0):
        monkeypatch.setattr(q, "_SAMPLE_STEP_M", step)
        _, detail = score_scenery(COORDS, sc)
        got.append((step, detail["viewpoint_count"], detail["viewpoint_per_km"]))
    counts = {c for _s, c, _r in got}
    assert counts == {2}, f"观景点个数应恒为 2（与步长无关），实得 {got}"
    # 每 km 密度只差在 total_km 这个采样估算量上（这条测试线只有 1.1km，粗步长下长度估计
    # 本身就偏一点），真实 89km 路线上 30m↔400m 都是 0.056。这里只要求量级一致。
    rates = [r for _s, _c, r in got]
    assert max(rates) / min(rates) < 1.15, f"每 km 密度不该随步长明显变化，实得 {got}"


def test_scenery_water_line_raises_water_ratio():
    sc = _sidecar([{"g": "scenery", "k": "line", "cat": "river",
                    "c": [[104.0, 30.0005], [104.01, 30.0005]]}])
    _, detail = score_scenery(COORDS, sc)
    assert detail["water_ratio"] > 0.5


# ---------- ④ 连续性与舒适度 ----------

def test_comfort_uniform_beats_switching():
    uniform = _graph((1, RouteEdge(2, 1000.0, "cycleway", surface=5)),
                     (2, RouteEdge(1, 1000.0, "cycleway", surface=5)))
    e_uniform = edges_along_route(uniform, COORDS)
    s_uniform = score_comfort(e_uniform)[0]
    mixed = _graph((1, RouteEdge(2, 1000.0, "cycleway", surface=5)),
                   (2, RouteEdge(1, 1000.0, "primary", surface=5)))
    # 用手工边序模拟频繁换类
    edges = [(RouteEdge(0, 100.0, "cycleway", surface=5), 100.0),
             (RouteEdge(0, 100.0, "primary", surface=5), 100.0)] * 20
    s_mixed = score_comfort(edges)[0]
    assert s_uniform > s_mixed


def test_comfort_rough_surface_lowers():
    smooth = [(RouteEdge(0, 1000.0, "cycleway", surface=5), 1000.0)]
    rough = [(RouteEdge(0, 1000.0, "cycleway", surface=1), 1000.0)]
    assert score_comfort(rough)[0] < score_comfort(smooth)[0]


# ---------- 合成 ----------

def test_combine_renormalizes_on_missing_dim():
    full = combine({"safety": (4.0, {}), "surface": (4.0, {}), "scenery": (4.0, {}), "comfort": (4.0, {})})
    assert full["stars"] == 4 and full["confidence"] == 1.0 and full["notes"] == []
    partial = combine({"safety": (4.0, {}), "surface": (None, {}), "scenery": (None, {}), "comfort": (4.0, {})})
    assert partial["overall"] == 4.0                 # 剩余维度权重重归一后仍为 4
    assert partial["confidence"] < 1.0
    assert partial["stars"] == 4
    assert partial["notes"]                          # 有降级说明


def test_combine_direction_and_clamp():
    hi = combine({"safety": (4.6, {}), "surface": (None, {}), "scenery": (None, {}), "comfort": (None, {})})
    lo = combine({"safety": (1.4, {}), "surface": (None, {}), "scenery": (None, {}), "comfort": (None, {})})
    assert hi["stars"] > lo["stars"]
    assert 1 <= lo["stars"] <= 5 and 1 <= hi["stars"] <= 5
    # 全缺 → 无星级
    empty = combine({"safety": (None, {}), "surface": (None, {}), "scenery": (None, {}), "comfort": (None, {})})
    assert empty["stars"] is None


# ---------- 端到端 ----------

def test_score_route_end_to_end():
    g = _graph((1, RouteEdge(2, 1000.0, "cycleway", surface=5, safety=5)),
               (2, RouteEdge(1, 1000.0, "cycleway", surface=5, safety=5)))
    sc = _sidecar([_area("park", "scenery")])
    q = score_route(g, COORDS, sc)
    assert q["stars"] is not None and 1 <= q["stars"] <= 5
    assert q["dimensions"]["safety"]["available"] is True
    assert q["dimensions"]["scenery"]["available"] is True
    assert q["labels"]["safety"] == "路权与安全"


def test_score_route_without_sidecar_drops_scenery():
    g = _graph((1, RouteEdge(2, 1000.0, "cycleway", surface=5, safety=5)),
               (2, RouteEdge(1, 1000.0, "cycleway", surface=5, safety=5)))
    q = score_route(g, COORDS, None)
    assert q["dimensions"]["scenery"]["available"] is False
    assert q["confidence"] < 1.0