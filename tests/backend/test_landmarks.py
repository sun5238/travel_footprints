"""沿途关键点（街道段 + 地标景点）：地图标注用的选区纯函数。

用手工小图 + 手工侧车 dict，不依赖 pyrosm/PBF。核心是守住用户那条硬约束
——**只要关键、不要凌乱**：类别门槛、同名去重、条数上限、就近间距。
"""

from __future__ import annotations

from travel.poi_sidecar import PoiSidecar, build_grid
from travel.quality import key_landmarks, key_roads, key_spots
from travel.routing import RouteEdge, RoutingGraph

# 一条正东走向的线：5 个节点，逐段串起来（距离在边上显式给，不靠经纬反算）
NODES = [(30.0, 100.0), (30.0, 100.01), (30.0, 100.02), (30.0, 100.03), (30.0, 100.04)]
ROUTE = [[lng, lat] for lat, lng in NODES]


def _road_graph(*, tail_cat: str = "primary", tail_len: float = 900.0) -> RoutingGraph:
    """0-1-2 同叫「人民南路」(tertiary, 各 1km)；2-3「天府大道」；3-4「短巷」(residential, 800m)。

    边距离**显式给死**：`key_roads` 读的是边上的 ``distance_m``。（注意别去改
    ``graph.adj[...]`` 里拿到的 RouteEdge——``_EdgeSeq`` 每次迭代都新建对象，改它改不到
    图里的 CSR 数组。）
    """
    g = RoutingGraph()
    for nid, (lat, lng) in enumerate(NODES):
        g.add_node(nid, lat, lng)
    for a, b, d, cat, name in [
        (0, 1, 1000.0, "tertiary", "人民南路"),
        (1, 2, 1000.0, "tertiary", "人民南路"),
        (2, 3, tail_len, tail_cat, "天府大道"),
        (3, 4, 800.0, "residential", "短巷"),
    ]:
        g.add_edge(a, RouteEdge(b, d, cat, name=name))
        g.add_edge(b, RouteEdge(a, d, cat, name=name))
    return g


def _sidecar(features: list[dict], bbox=(29.0, 99.0, 31.0, 101.0)) -> PoiSidecar:
    return PoiSidecar({
        "v": 1, "bbox": list(bbox), "cell_deg": 0.05,
        "grid": build_grid(features, 0.05), "features": features,
    })


# ---------- 街道段 ----------

def test_key_roads_merges_adjacent_same_name():
    """同一条街被 OSM 切成多段，必须合并成一段，而不是同一名字标好几遍。"""
    roads = key_roads(ROUTE, _road_graph())
    names = [r["name"] for r in roads]
    assert names.count("人民南路") == 1
    assert [r["length_m"] for r in roads if r["name"] == "人民南路"] == [2000]  # 两段 1000m 合并


def test_key_roads_anchors_at_segment_start():
    """标注点落在**段起点**（进入这条街的位置），不是段中点。

    "从这里开始走人民南路"读起来才对得上转向；标在中点像"这段路中间有个地名"。
    人民南路 = 边 0-1 + 1-2 合并 → 起点就是路线起点 NODES[0]；
    天府大道 = 边 2-3 → 起点是 NODES[2]。
    """
    roads = {r["name"]: r for r in key_roads(ROUTE, _road_graph())}
    assert (roads["人民南路"]["lat"], roads["人民南路"]["lng"]) == (30.0, 100.0)
    assert (roads["天府大道"]["lat"], roads["天府大道"]["lng"]) == (30.0, 100.02)


def test_key_roads_ranks_by_length_times_importance():
    """长度 × 权重：2km 的 tertiary 应压过 0.9km 的 primary。

    纯等级排序会让一条略过的高速/主干碎段盖过走得最长的那条路，而"路线骨架"显然是被
    走得最长的那几条。
    """
    roads = key_roads(ROUTE, _road_graph())
    assert [r["name"] for r in roads] == ["人民南路", "天府大道"]


def test_key_roads_drops_minor_category():
    """毛细血管类别（residential）再长也不标——标出来只会糊满地图。

    「短巷」长 800m，长度门槛拦不住它，只能是**类别门槛**把它挡掉。
    """
    assert all(r["name"] != "短巷" for r in key_roads(ROUTE, _road_graph()))
    # 同一条边换成 primary → 立刻进入候选（证明上面的排除确实来自类别，而不是别的）
    assert "天府大道" in [r["name"] for r in key_roads(ROUTE, _road_graph(tail_cat="primary"))]
    assert "天府大道" not in [r["name"] for r in key_roads(ROUTE, _road_graph(tail_cat="residential"))]


def test_key_roads_drops_too_short_segment():
    """过短的碎段不标：真实数据里一条 339m 的 trunk 碎段曾把 5km 的次干道挤下去。"""
    assert "天府大道" not in [r["name"] for r in key_roads(ROUTE, _road_graph(tail_len=300.0))]
    assert "天府大道" in [r["name"] for r in key_roads(ROUTE, _road_graph(tail_len=900.0))]


def test_key_roads_without_graph_or_route():
    assert key_roads(ROUTE, None) == []
    assert key_roads([], _road_graph()) == []


# ---------- 地标景点 ----------

def _spot(name: str, cat: str, kind: str, coords) -> dict:
    f = {"g": "scenery", "cat": cat, "k": kind, "c": coords}
    if name:
        f["n"] = name
    return f


def test_key_spots_filters_by_distance_and_requires_name():
    near = _spot("近景点", "viewpoint", "point", [100.005, 30.0])       # 贴线
    far = _spot("远景点", "peak", "point", [100.5, 30.0])              # 远超阈值
    unnamed = _spot("", "attraction", "point", [100.0051, 30.0])       # 无名 → 不标
    not_spot = {"g": "scenery", "cat": "water", "k": "area", "n": "某水库",
                "c": [[100.0, 30.0], [100.01, 30.0], [100.01, 30.01], [100.0, 30.0]]}
    got = key_spots(ROUTE, _sidecar([near, far, unnamed, not_spot]))
    assert [s["name"] for s in got] == ["近景点"]  # 水/绿地面不是"景点"，不参与


def test_key_spots_min_gap_avoids_stacked_labels():
    """景区和它里面的那座桥往往只隔一两百米 —— 两个标签会叠在一起，只留最近的一个。"""
    a = _spot("景区", "attraction", "point", [100.005, 30.0])
    b = _spot("里面的桥", "attraction", "point", [100.0052, 30.0])  # 距 a ≈ 20m
    c = _spot("远处的塔", "viewpoint", "point", [100.02, 30.0])     # 距 a ≈ 1.5km
    got = key_spots(ROUTE, _sidecar([a, b, c]))
    assert [s["name"] for s in got] == ["景区", "远处的塔"]


def test_key_spots_stops_at_limit():
    feats = [
        _spot(f"景点{i}", "viewpoint", "point", [100.0 + 0.004 * (i + 1), 30.0])
        for i in range(6)
    ]
    assert len(key_spots(ROUTE, _sidecar(feats))) == 2  # 默认上限 2


def test_key_spots_requires_coverage():
    feats = [_spot("近景点", "viewpoint", "point", [100.005, 30.0])]
    # 侧车只覆盖 100.0~100.01，而路线一路到 100.03 → 不认这份数据（不许"猜"）
    sc = _sidecar(feats, bbox=(29.9, 100.0, 30.1, 100.005))
    assert key_spots(ROUTE, sc) == []


def test_key_spots_without_sidecar():
    assert key_spots(ROUTE, None) == []


# ---------- 合并入口 ----------

def test_key_landmarks_roads_first_then_spots():
    sc = _sidecar([_spot("近景点", "viewpoint", "point", [100.005, 30.0])])
    got = key_landmarks(ROUTE, _road_graph(), sc)
    assert [k["kind"] for k in got] == ["road", "road", "spot"]  # 街道（骨架）在前
    assert all({"kind", "name", "category", "lat", "lng"} <= set(k) for k in got)


def test_key_landmarks_never_raises_on_bad_input():
    """标注是锦上添花：图/侧车是坏的也不能把剖面主流程带崩，只返回已有的部分。"""
    class Boom:
        def __getattr__(self, _n):  # 任何属性访问都炸
            raise RuntimeError("boom")

    got = key_landmarks(ROUTE, Boom(), Boom())  # type: ignore[arg-type]
    assert got == []