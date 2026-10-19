"""M4 路由引擎纯函数（S2）：三模式×档位边权 + 禁行类别 + POI 风景折扣 + 多途经点 A*。

用手工小图断言确定性行为，不依赖真实 OSM/PBF 数据（构建工具属于后置切片）。
"""

from __future__ import annotations

import pytest

from travel.routing import RouteEdge, RoutingGraph, plan_route


# ---- 图：S-E 两可选路径（公路 vs 绿道），供骑行测试 ----

GREENWAY_S = (30.0, 100.0)
GREENWAY_E = (30.0, 100.03)
# 公路线（tertiary，2.5km）：S → R → E
# 绿道线（cycleway，9km 更长）：S → G1 → G2 → E


def _greenway_graph() -> RoutingGraph:
    g = RoutingGraph()
    # 0=S 1=R 2=E 3=G1 4=G2
    for nid, (lat, lng) in enumerate([GREENWAY_S, (30.0, 100.015), GREENWAY_E, (30.0, 100.01), (30.0, 100.02)]):
        g.add_node(nid, lat, lng)
    for a, b, d in [(0, 1, 1250), (1, 2, 1250), (0, 3, 3000), (3, 4, 3000), (4, 2, 3000)]:
        g.add_edge(a, RouteEdge(b, d, "tertiary" if b == 1 or a == 1 else "cycleway"))
        g.add_edge(b, RouteEdge(a, d, "tertiary" if a == 1 or b == 1 else "cycleway"))
    return g


# ---- 图：motorway（6km） vs secondary（8km，南绕），供自驾档位/POI 测试 ----


def _driving_graph() -> RoutingGraph:
    g = RoutingGraph()
    # 0=S 1=M1 6=E（motorway 直线 lat30）；3/4/5=secondary（南绕 lat29.95）
    coords = {
        0: (30.0, 100.0),
        1: (30.0, 100.02),
        6: (30.0, 100.04),
        3: (29.95, 100.01),
        4: (29.95, 100.02),
        5: (29.95, 100.03),
    }
    for nid, coord in coords.items():
        g.add_node(nid, *coord)
    edges = [
        (0, 1, 3000, "motorway"), (1, 6, 3000, "motorway"),
        (0, 3, 2750, "secondary"), (3, 4, 1500, "secondary"),
        (4, 5, 1500, "secondary"), (5, 6, 2250, "secondary"),
    ]
    for a, b, d, cat in edges:
        g.add_edge(a, RouteEdge(b, d, cat))
        g.add_edge(b, RouteEdge(a, d, cat))
    return g


def _pts(*coords) -> list[dict[str, float | None]]:
    return [{"name": "", "lat": lat, "lng": lng, "pos_kind": "exact"} for lat, lng in coords]


def _line_coords(result) -> list[tuple[float, float]]:
    assert result is not None
    return [(round(c[1], 5), round(c[0], 5)) for c in result["line"]["coordinates"]]


# ---------- 输出形状与几何 ----------

def test_plan_route_output_shape():
    g = _greenway_graph()
    result = plan_route(g, _pts(GREENWAY_S, GREENWAY_E), mode="cycling", profile="balanced")
    assert result is not None
    assert set(result) == {"line", "distance_km", "time_min"}
    assert result["line"]["type"] == "LineString"
    assert isinstance(result["line"]["coordinates"], list)
    # GeoJSON 为 [lng, lat]
    assert all(
        isinstance(c, list) and len(c) == 2 and isinstance(c[0], float) and isinstance(c[1], float)
        for c in result["line"]["coordinates"]
    )
    assert result["distance_km"] > 0


def test_plan_route_less_than_two_located_points():
    g = _greenway_graph()
    assert plan_route(g, [{"lat": 30.0, "lng": 100.0}]) is None
    assert plan_route(g, []) is None


def test_plan_route_snaps_to_nearest_node():
    g = _greenway_graph()
    # 起点/终点略偏 → 吸附到 S/E 节点
    result = plan_route(g, _pts((30.0002, 100.0003), (30.0002, 100.0302)), mode="cycling", profile="balanced")
    assert _line_coords(result)[0] == GREENWAY_S
    assert _line_coords(result)[-1] == GREENWAY_E


# ---------- 模式×档位偏好 ----------

def test_cycling_balanced_prefers_shorter_road():
    g = _greenway_graph()
    result = plan_route(g, _pts(GREENWAY_S, GREENWAY_E), mode="cycling", profile="balanced")
    assert _line_coords(result) == [GREENWAY_S, (30.0, 100.015), GREENWAY_E]
    assert result["distance_km"] == 2.5


def test_plan_route_avoid_edges_switches_to_alternative():
    """avoid_edges 命中基线有向边 → 换走另一条绿道路线（方案A 备选核心）。

    基线 S→R→E（tertiary 2.5km）；把这条路的双向边标记为 avoid 后，A* 改走
    S→G1→G2→E（cycleway 9km）。惩罚（乘 _AVOID_FACTOR）非封路：蓝图仍连通。
    """
    g = _greenway_graph()
    pts = _pts(GREENWAY_S, GREENWAY_E)
    baseline = plan_route(g, pts, mode="cycling", profile="balanced")
    assert _line_coords(baseline) == [GREENWAY_S, (30.0, 100.015), GREENWAY_E]
    avoid = {(0, 1), (1, 0), (1, 2), (2, 1)}  # 基线两条 tertiary 有向边的双向标记
    alt = plan_route(g, pts, mode="cycling", profile="balanced", avoid_edges=avoid)
    assert _line_coords(alt) == [GREENWAY_S, (30.0, 100.01), (30.0, 100.02), GREENWAY_E]
    assert alt is not None
    assert alt["distance_km"] == 9.0


def test_plan_loop_candidates_finds_closed_ring_through_anchor():
    """环线模式核心：多源 BFS 从锚点收出"经过该点"的闭合环（greenway 图 S 在环上）。

    greenway 图：S-R-E-G2-G1-S 构成 11.5km 环。起点=S 应产出该环且首尾闭合。
    """
    from travel.routing import plan_loop_candidates

    g = _greenway_graph()
    cands = plan_loop_candidates(g, 30.0, 100.0, mode="cycling", min_perimeter_km=1.0)
    assert cands, "S 在环上应至少产出一条环"
    c0 = cands[0]
    coords = c0["line"]["coordinates"]
    assert coords[0] == coords[-1]  # 闭合 LineString
    assert c0["distance_km"] == pytest.approx(11.5, abs=0.5)


def test_plan_loop_candidates_no_ring_on_bridge_tip():
    """锚点挂在树梢（无环）→ 返回 []（多源 BFS 无可汇合）。"""
    from travel.routing import plan_loop_candidates

    g = RoutingGraph()
    for nid, (lat, lng) in enumerate([(30.0, 100.0), (30.0, 100.01)]):
        g.add_node(nid, lat, lng)
    g.add_edge(0, RouteEdge(1, 1000, "tertiary"))
    g.add_edge(1, RouteEdge(0, 1000, "tertiary"))
    assert plan_loop_candidates(g, 30.0, 100.0, mode="cycling", min_perimeter_km=1.0) == []


# ---- 环绕中心环（绕景区/环湖）：平面面遍历 ----

# 方形环（4 角），用于"包围中心"的基本断言
_SQUARE = {0: (30.00, 104.00), 1: (30.00, 104.02), 2: (30.02, 104.02), 3: (30.02, 104.00)}


def _ring_graph(coords: dict[int, tuple[float, float]]) -> RoutingGraph:
    """按给定节点序闭合成环（双向边，residential），距离用真实 haversine。"""
    from travel.routing import haversine_km

    g = RoutingGraph()
    order = list(coords)
    for nid, (lat, lng) in coords.items():
        g.add_node(nid, lat, lng)
    for i in range(len(order)):
        a, b = order[i], order[(i + 1) % len(order)]
        (la, ln), (lb, lc) = coords[a], coords[b]
        d = haversine_km(la, ln, lb, lc) * 1000.0
        g.add_edge(a, RouteEdge(b, d, "residential"))
        g.add_edge(b, RouteEdge(a, d, "residential"))
    return g


def _square_graph() -> RoutingGraph:
    return _ring_graph(_SQUARE)


def _half_square_graph() -> RoutingGraph:
    """方形环 + 一条把方一分为二的弦（西中 4 ↔ 东中 5）：两个内部面，各 ≈ 半周长。"""
    from travel.routing import haversine_km

    coords = {
        0: (30.00, 104.00),  # 西南
        1: (30.00, 104.02),  # 东南
        2: (30.02, 104.02),  # 东北
        3: (30.02, 104.00),  # 西北
        4: (30.01, 104.00),  # 西中
        5: (30.01, 104.02),  # 东中
    }
    g = RoutingGraph()
    for nid, (lat, lng) in coords.items():
        g.add_node(nid, lat, lng)
    # 外环：西边 0→4→3，北边 3→2，东边 2→5→1，南边 1→0；弦 4↔5 把方一分为二
    for a, b in [(0, 4), (4, 3), (3, 2), (2, 5), (5, 1), (1, 0), (4, 5)]:
        (la, ln), (lb, lc) = coords[a], coords[b]
        d = haversine_km(la, ln, lb, lc) * 1000.0
        g.add_edge(a, RouteEdge(b, d, "residential"))
        g.add_edge(b, RouteEdge(a, d, "residential"))
    return g


def test_plan_enclosing_loop_ring_around_center():
    """环绕中心：中心落在方形环内 → 收出该环（闭合、周长≈环周长）。"""
    from travel.routing import plan_enclosing_loop

    g = _square_graph()
    cands = plan_enclosing_loop(
        g, 30.01, 104.01, mode="driving", min_perimeter_km=1.0, max_perimeter_km=100.0
    )
    assert cands
    c0 = cands[0]
    coords = c0["line"]["coordinates"]
    assert coords[0] == coords[-1]  # 闭合
    assert c0["distance_km"] == pytest.approx(8.3, abs=0.6)  # 0.02°×0.02° 方环


def test_plan_enclosing_loop_empty_when_center_outside():
    """中心不在任何环内 → 无包围面 → []。"""
    from travel.routing import plan_enclosing_loop

    g = _square_graph()
    assert plan_enclosing_loop(
        g, 30.5, 104.5, mode="driving", min_perimeter_km=1.0, max_perimeter_km=100.0
    ) == []


def test_plan_enclosing_loop_picks_smallest_containing_face():
    """方环被一条弦一分为二：中心在某一半 → 收该半面（小于整环），验证取"最小包围面"。"""
    from travel.routing import plan_enclosing_loop

    g = _half_square_graph()
    cands = plan_enclosing_loop(
        g, 30.015, 104.01, mode="driving", min_perimeter_km=1.0, max_perimeter_km=100.0
    )
    assert cands
    km = cands[0]["distance_km"]
    assert km < 8.0  # 小于整方环（8.3），说明取的是半面而非外框
    assert km == pytest.approx(6.1, abs=0.8)


def test_plan_enclosing_loop_start_node_on_ring():
    """出发/回到点落在环上（离 anchor 最近的环节点）。"""
    from travel.routing import plan_enclosing_loop

    g = _square_graph()
    cands = plan_enclosing_loop(
        g, 30.01, 104.01, mode="driving", anchor_lat=30.02, anchor_lng=104.02,
        min_perimeter_km=1.0, max_perimeter_km=100.0,
    )
    assert cands
    c = cands[0]["line"]["coordinates"]
    # 首点应贴近 anchor (30.02,104.02) 所在的角点
    assert abs(c[0][1] - 30.02) < 0.005 and abs(c[0][0] - 104.02) < 0.005
    assert c[0] == c[-1]


def test_cycling_greenway_prefers_greenway_even_if_longer():
    g = _greenway_graph()
    result = plan_route(g, _pts(GREENWAY_S, GREENWAY_E), mode="cycling", profile="greenway")
    assert result is not None
    # 绿道线 S→G1→G2→E，虽 9km 长于公路 2.5km，仍被选中
    assert _line_coords(result) == [
        GREENWAY_S, (30.0, 100.01), (30.0, 100.02), GREENWAY_E,
    ]


@pytest.mark.parametrize("profile", ["balanced", "fast"])
def test_driving_prefers_motorway_without_poi(profile):
    g = _driving_graph()
    result = plan_route(g, _pts((30.0, 100.0), (30.0, 100.04)), mode="driving", profile=profile)
    assert _line_coords(result) == [(30.0, 100.0), (30.0, 100.02), (30.0, 100.04)]
    assert result["distance_km"] == 6.0


def test_driving_scenic_without_poi_still_prefers_motorway():
    g = _driving_graph()
    result = plan_route(g, _pts((30.0, 100.0), (30.0, 100.04)), mode="driving", profile="scenic")
    assert _line_coords(result) == [(30.0, 100.0), (30.0, 100.02), (30.0, 100.04)]


def test_driving_scenic_with_poi_prefers_scenic_secondary():
    g = _driving_graph()
    # 景点在 secondary 中段（远离 motorway 直线走廊）
    result = plan_route(
        g,
        _pts((30.0, 100.0), (30.0, 100.04)),
        mode="driving",
        profile="scenic",
        pois=[(29.95, 100.02)],
    )
    assert _line_coords(result) == [
        (30.0, 100.0), (29.95, 100.01), (29.95, 100.02), (29.95, 100.03), (30.0, 100.04),
    ]
    assert result["distance_km"] == 8.0


# ---------- 禁行类别 ----------

def test_walking_and_cycling_refuse_motorway_only_corridor():
    g = RoutingGraph()
    g.add_node(0, 30.0, 100.0)
    g.add_node(1, 30.0, 100.02)
    g.add_edge(0, RouteEdge(1, 2200, "motorway"))
    g.add_edge(1, RouteEdge(0, 2200, "motorway"))
    assert plan_route(g, _pts((30.0, 100.0), (30.0, 100.02)), mode="walking") is None
    assert plan_route(g, _pts((30.0, 100.0), (30.0, 100.02)), mode="cycling") is None


def test_walking_uses_footway_when_available():
    g = RoutingGraph()
    g.add_node(0, 30.0, 100.0)
    g.add_node(1, 30.0, 100.02)
    g.add_node(2, 30.0, 100.01)
    # motorway 直连仍禁行，但 footway 绕行可达
    g.add_edge(0, RouteEdge(1, 2200, "motorway"))
    g.add_edge(1, RouteEdge(0, 2200, "motorway"))
    g.add_edge(0, RouteEdge(2, 1400, "footway"))
    g.add_edge(2, RouteEdge(1, 1400, "footway"))
    g.add_edge(2, RouteEdge(0, 1400, "footway"))
    g.add_edge(1, RouteEdge(2, 1400, "footway"))
    result = plan_route(g, _pts((30.0, 100.0), (30.0, 100.02)), mode="walking")
    assert _line_coords(result) == [(30.0, 100.0), (30.0, 100.01), (30.0, 100.02)]


# ---------- 多途经点 ----------

def test_multi_point_route_passes_through_via():
    g = RoutingGraph()
    # 链：S(0)→A(1)→V(2)→B(3)→E(4)，外加 S→C(5)→E 捷径（2.6km，但必经 V 则不走捷径）
    for nid, (lat, lng) in enumerate(
        [(30.0, 100.0), (30.0, 100.01), (30.0, 100.02), (30.0, 100.03), (30.0, 100.04), (30.0, 100.02)]
    ):
        g.add_node(nid, lat, lng)
    for a, b, d in [(0, 1, 1200), (1, 2, 1200), (2, 3, 1200), (3, 4, 1200), (0, 5, 1300), (5, 4, 1300)]:
        g.add_edge(a, RouteEdge(b, d, "tertiary"))
        g.add_edge(b, RouteEdge(a, d, "tertiary"))
    result = plan_route(
        g,
        _pts((30.0, 100.0), (30.0, 100.02), (30.0, 100.04)),
        mode="driving",
        profile="balanced",
    )
    assert result is not None
    # 途经点 (30,100.02) 在线上；全程链 4×1.2km，绕开 2.6km 捷径
    assert (30.0, 100.02) in _line_coords(result)
    assert result["distance_km"] == 4.8


def test_coords_less_via_point_is_skipped():
    g = _greenway_graph()
    # 中间带一个无坐标点（仅标注），路由跳过它 S→E 直达
    pts = [
        {"name": "", "lat": 30.0, "lng": 100.0, "pos_kind": "exact"},
        {"name": "", "lat": None, "lng": None, "pos_kind": "none"},
        {"name": "", "lat": 30.0, "lng": 100.03, "pos_kind": "exact"},
    ]
    result = plan_route(g, pts, mode="cycling", profile="balanced")
    assert _line_coords(result) == [GREENWAY_S, (30.0, 100.015), GREENWAY_E]

# ---------- 时间制代价 + 转角/连续性惩罚（Phase 1） ----------

def test_edge_cost_is_time_based():
    from travel.routing import _edge_cost

    g = _greenway_graph()
    # 同为 1km：骑行道更快(18)且偏好更优 → 代价(分钟)低于主干道(11)
    cyc = _edge_cost(g, 0, RouteEdge(3, 1000, "cycleway"), "cycling", "balanced", None)
    ter = _edge_cost(g, 0, RouteEdge(1, 1000, "tertiary"), "cycling", "balanced", None)
    assert cyc is not None and ter is not None and cyc < ter
    # 禁行类别 → None（骑行禁 motorway）
    assert _edge_cost(g, 0, RouteEdge(1, 1000, "motorway"), "cycling", "balanced", None) is None


def test_turn_penalty_monotonic():
    from travel.routing import _turn_penalty

    a, b = (30.0, 100.0), (30.0, 100.01)
    assert _turn_penalty(None, a, b) == 0.0                # 起点无来向
    assert _turn_penalty(a, b, (30.0, 100.02)) == 0.0      # 直线 0°
    p30 = _turn_penalty(a, b, (30.005, 100.02))            # ~30°
    p90 = _turn_penalty(a, b, (30.01, 100.01))             # ~90°
    p180 = _turn_penalty(a, b, (30.0, 100.0))              # 折回 = 180°
    assert 0 < p30 < p90 < p180


def test_switch_penalty_quiet_vs_traffic():
    from travel.routing import _switch_penalty

    assert _switch_penalty(None, "cycleway") == 0.0
    assert _switch_penalty("cycleway", "cycleway") == 0.0
    same_group = _switch_penalty("tertiary", "residential")  # 均非安静路
    cross = _switch_penalty("cycleway", "tertiary")          # 安静路↔机动车道
    assert cross > same_group > 0


def test_route_prefers_straight_over_slightly_shorter_bent():
    """转角惩罚：略短但带 ~98° 转角的折路应让位于稍长的直路。

    直连 2450m（10.50min） vs 折路 2400m + 一次转角(~0.40min)=10.69min → 选直连。
    """
    g = RoutingGraph()
    S, M, E = (30.0, 100.0), (30.005, 100.005), (30.0, 100.01)
    for nid, (lat, lng) in enumerate([S, M, E]):
        g.add_node(nid, lat, lng)
    for a, b, d in [(0, 1, 1200), (1, 2, 1200), (0, 2, 2450)]:
        g.add_edge(a, RouteEdge(b, d, "tertiary"))
        g.add_edge(b, RouteEdge(a, d, "tertiary"))
    result = plan_route(g, _pts(S, E), mode="cycling", profile="balanced")
    assert _line_coords(result) == [S, E]


# ---------- 度2链收缩 ----------

def test_contraction_collapses_short_degree2_chain():
    from travel.routing import _contraction

    # S(0)-a(1)-E(2)，a 度2、两段各 100m（<收缩上限 300m）→ a 被收缩掉
    g = RoutingGraph()
    for nid, (lat, lng) in enumerate([(30.0, 100.0), (30.0, 100.001), (30.0, 100.002)]):
        g.add_node(nid, lat, lng)
    for a, b in [(0, 1), (1, 2)]:
        g.add_edge(a, RouteEdge(b, 100, "tertiary"))
        g.add_edge(b, RouteEdge(a, 100, "tertiary"))
    c = _contraction(g)
    assert c.rep(0) == 0 and c.rep(2) == 2
    assert c.rep(1) != 1  # 中间形状点被收缩
    # 但输出路径仍还原出中间点、里程不变
    r = plan_route(g, _pts((30.0, 100.0), (30.0, 100.002)), mode="driving")
    assert _line_coords(r) == [(30.0, 100.0), (30.0, 100.001), (30.0, 100.002)]
    assert r["distance_km"] == 0.2


def test_contraction_start_on_interior_node_no_backtrack():
    """起点吸附落在被收缩的链内节点 → 归位到**近端**，不得折返绕远。"""
    g = RoutingGraph()
    for nid, (lat, lng) in enumerate([(30.0, 100.0), (30.0, 100.001), (30.0, 100.002)]):
        g.add_node(nid, lat, lng)
    for a, b in [(0, 1), (1, 2)]:
        g.add_edge(a, RouteEdge(b, 100, "tertiary"))
        g.add_edge(b, RouteEdge(a, 100, "tertiary"))
    # 起点吸附到中点节点 1，终点节点 2 → 路径应为 [1, 2]，不能出现 [1,0,1,2]
    r = plan_route(g, _pts((30.0, 100.001), (30.0, 100.002)), mode="driving")
    coords = _line_coords(r)
    assert coords[0] == (30.0, 100.001)
    assert coords == [(30.0, 100.001), (30.0, 100.002)]


# ---------- 预估骑行时间 + 性格注册表 ----------

def test_alt_profiles_are_fast_straight_greenway():
    from travel.routing import _ALT_PROFILES

    assert _ALT_PROFILES == ["fast", "straight", "greenway"]


def test_route_time_min_sums_by_category():
    # S→R→E tertiary 2.5km @14km/h ≈ 10.7 min（物理时间，不含性格权重）
    g = _greenway_graph()
    r = plan_route(g, _pts(GREENWAY_S, GREENWAY_E), mode="cycling", profile="balanced")
    assert r["time_min"] == pytest.approx(2.5 / 14 * 60, abs=0.3)
    # 绿道 9km @18km/h = 30 min
    from travel.routing import route_time_min

    g2 = _greenway_graph()
    cyc = [[100.0, 30.0], [100.01, 30.0], [100.03, 30.0]]
    assert route_time_min(g2, cyc, "cycling") >= 0.0


def test_straight_profile_penalizes_turns_more_than_fast():
    from travel.routing import _PROFILE_TURN

    assert _PROFILE_TURN["straight"] > _PROFILE_TURN["fast"]


# ---------- A* 预算超限：抛异常而非静默画直线 ----------

def test_a_star_raises_budget_exceeded_not_straight_line():
    from travel.routing import AStarBudgetExceeded, _a_star

    g = _greenway_graph()
    # 预算设 1 → 立刻超限
    with pytest.raises(AStarBudgetExceeded):
        _a_star(g, 0, 2, "cycling", "balanced", None, max_expansions=1)
    # 继承 ValueError → API 走 400（而非 500），且与"不可达"(None) 区分
    assert issubclass(AStarBudgetExceeded, ValueError)


# ---------- 路名：CSR 去重表 + 二进制往返 ----------

def test_edge_name_interned_and_roundtrips_through_binary(tmp_path):
    """路名靠去重表存下标（同一条路切成多段极易重名），且必须能过子进程二进制往返。

    这是"沿途主要街道"标注的数据来源：父进程读回的图若丢了名字，标注就只剩空白。
    """
    from travel.routing import dump_graph_binary, load_graph_binary

    g = RoutingGraph()
    for nid, (lat, lng) in enumerate([(30.0, 100.0), (30.0, 100.01), (30.0, 100.02)]):
        g.add_node(nid, lat, lng)
    g.add_edge(0, RouteEdge(1, 1000.0, "secondary", name="人民南路"))
    g.add_edge(1, RouteEdge(0, 1000.0, "secondary", name="人民南路"))
    g.add_edge(1, RouteEdge(2, 1000.0, "residential", name="人民南路"))  # 同名 → 复用同一表项
    g.add_edge(2, RouteEdge(1, 1000.0, "residential"))
    g.finalize()
    assert g._names == ["人民南路"]  # 去重：三条命名边只占一条表项

    back = load_graph_binary(dump_graph_binary(g, tmp_path / "g.bin"))
    names = {(e.target, e.name) for e in back.adj[1]}
    assert (0, "人民南路") in names
    assert (2, "人民南路") in names
    assert [e.name for e in back.adj[2]] == [None]  # 无名边 → None，不是空串
    assert back._names == ["人民南路"]


def test_binary_rejects_version_mismatch(tmp_path):
    """格式改了就要能被明确拒掉，而不是按错位字节读出一张乱图。"""
    from travel.routing import _BIN_MAGIC, dump_graph_binary, load_graph_binary

    p = tmp_path / "g.bin"
    dump_graph_binary(_greenway_graph(), p)
    raw = bytearray(p.read_bytes())
    assert raw[:4] == _BIN_MAGIC
    # 把 header 里的版本号 2 改成 1（等长替换，不动其余字节、不改 header 长度）
    j = raw.index(b'"v":') + 4
    while raw[j : j + 1] == b" ":
        j += 1
    raw[j] = ord("1")
    p.write_bytes(bytes(raw))
    with pytest.raises(ValueError, match="版本不符"):
        load_graph_binary(p)
