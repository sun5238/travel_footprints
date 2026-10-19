"""走廊包：按起终点折线自动定走廊 bbox + **有界收敛**（跨市/跨省路线）。

思路（DESIGN §7.1）：跨区域不"拼两张图"，而是按起终点（+途经点）折线的两侧 buffer
建**一张覆盖整条路线的单图**——无接缝、体积有界。走廊只依赖起终点、不依赖最终路线，
故不存在"先有路线才有走廊"的循环。

收敛：初值 ``buffer = max(_MIN_BUFFER_KM, ratio × 起终点直线距离)``；建图→规划后，若
规划失败、或有途经点贴着走廊边 → buffer 翻倍重拉，**最多 _MAX_ROUNDS 轮**；仍不收敛
则接受并标记 ``corridor-limited``（不静默给错结果）。

纯几何函数 + 一个接受 ``build_graph``/``plan`` 回调的编排函数（可注入假实现单测）。
"""

from __future__ import annotations

import math
from typing import Callable

from .routing import RoutingGraph, haversine_km

_MIN_BUFFER_KM = 15.0
_BUFFER_RATIO = 0.25
_MAX_ROUNDS = 3
_WIDEN_FACTOR = 2.0
_EDGE_MARGIN_KM = 2.0
_KM_PER_DEG = 111.0


def straight_distance_km(points: list[tuple[float, float]]) -> float:
    """起终点直线距离（km）；不足两点 → 0。points 为 (lat,lng)。"""
    if len(points) < 2:
        return 0.0
    (la1, ln1), (la2, ln2) = points[0], points[-1]
    return haversine_km(la1, ln1, la2, ln2)


def buffer_km_for(points: list[tuple[float, float]], ratio: float = _BUFFER_RATIO) -> float:
    """自适应 buffer：``max(_MIN_BUFFER_KM, ratio × 起终点直线距离)``。"""
    return max(_MIN_BUFFER_KM, ratio * straight_distance_km(points))


def _degs(buffer_km: float, mid_lat: float) -> tuple[float, float]:
    """buffer(km) → (dlat, dlng) 度（经度随纬度收缩）。"""
    dlat = buffer_km / _KM_PER_DEG
    dlng = buffer_km / max(_KM_PER_DEG * math.cos(math.radians(mid_lat)), 1e-6)
    return dlat, dlng


def corridor_bbox(points: list[tuple[float, float]], buffer_km: float) -> tuple[float, float, float, float]:
    """折线外包框 + 两侧 buffer → ``(south, west, north, east)``。"""
    lats = [p[0] for p in points]
    lngs = [p[1] for p in points]
    mid_lat = (min(lats) + max(lats)) / 2.0
    dlat, dlng = _degs(buffer_km, mid_lat)
    return (min(lats) - dlat, min(lngs) - dlng, max(lats) + dlat, max(lngs) + dlng)


def loop_bbox(anchor: tuple[float, float], radius_km: float) -> tuple[float, float, float, float]:
    """环线的外接框（锚点 ± radius，**不是** O-D 带状）。"""
    dlat, dlng = _degs(radius_km, anchor[0])
    return (anchor[0] - dlat, anchor[1] - dlng, anchor[0] + dlat, anchor[1] + dlng)


# ---------- 外接框 → 走廊几何（建图子进程据此做带状裁剪，见 packbuild.corridor_polygon）----------
#
# 收敛循环 ``adaptive_corridor`` 只把**外接框**交给 build 回调，而带状多边形还需要原始的
# buffer/radius。二者的换算只走 ``_degs`` 的纬向一支（``dlat = km / _KM_PER_DEG``，与纬度
# 无关），故可精确反解——下面的逆函数与 ``corridor_bbox``/``loop_bbox`` 是一对，改动其一
# 必须同步另一个（test_corridor 有往返测试守着）。

def buffer_from_bbox(points: list[tuple[float, float]], bbox: tuple[float, float, float, float]) -> float:
    """``corridor_bbox(points, buf)`` 的逆：从外接框反解出当时的 buffer(km)。"""
    s, _w, n, _e = bbox
    lats = [p[0] for p in points]
    span = (max(lats) - min(lats)) if lats else 0.0
    return max(0.0, (n - s - span) / 2.0 * _KM_PER_DEG)


def radius_from_bbox(bbox: tuple[float, float, float, float]) -> float:
    """``loop_bbox(anchor, radius)`` 的逆：从外接框反解出半径(km)。"""
    s, _w, n, _e = bbox
    return (n - s) / 2.0 * _KM_PER_DEG


def line_corridor(points: list[tuple[float, float]], buffer_km: float) -> dict:
    """O-D（或单点）走廊的**几何描述**：纯数据，交给建图子进程 buffer 成带状多边形。

    这里不做 buffer 运算——shapely 只在构建期依赖（backend/.pylibs），落不到运行期的
    ``corridor.py`` 里；实际成形的在子进程（见 packbuild.corridor_polygon）。
    """
    return {"points": [[la, ln] for la, ln in points], "buffer_km": float(buffer_km)}


def loop_corridor(anchor: tuple[float, float], radius_km: float) -> dict:
    """环线走廊的几何描述（锚点 + 半径 → 圆盘）。"""
    return {"anchor": [anchor[0], anchor[1]], "radius_km": float(radius_km)}


def near_edge(lat: float, lng: float, bbox: tuple[float, float, float, float], margin_km: float = _EDGE_MARGIN_KM) -> bool:
    """点是否贴近（margin 内）某条走廊边界。"""
    s, w, n, e = bbox
    dlat, dlng = _degs(margin_km, lat)
    return lat <= s + dlat or lat >= n - dlat or lng <= w + dlng or lng >= e - dlng


def should_widen(
    planned: list[tuple[float, float]],
    bbox: tuple[float, float, float, float],
    planned_ok: bool = True,
    margin_km: float = _EDGE_MARGIN_KM,
) -> bool:
    """是否需要扩走廊：规划失败，或有落点贴边。

    不含"过于顺直"判据——真直的河谷/运河路会误伤（见 plan 风险）。
    """
    if not planned_ok:
        return True
    return any(near_edge(la, ln, bbox, margin_km) for la, ln in planned)


def adaptive_corridor(
    points: list[tuple[float, float]],
    build_graph: Callable[[tuple[float, float, float, float]], RoutingGraph],
    plan: Callable[[RoutingGraph], tuple[bool, list[tuple[float, float]]]],
    *,
    is_loop: bool = False,
    anchor: tuple[float, float] | None = None,
    radius_km: float | None = None,
    start_buffer_km: float | None = None,
    max_rounds: int = _MAX_ROUNDS,
) -> tuple[RoutingGraph, tuple[float, float, float, float], str]:
    """建→规划→（不够就扩 buffer）循环，≤ max_rounds 轮。

    ``plan(graph) -> (planned_ok, planned_points)``（points 为 (lat,lng)）。
    返回 ``(graph, bbox, marker)``，marker ∈ {"ok", "corridor-limited"}。
    """
    buf = start_buffer_km if start_buffer_km is not None else buffer_km_for(points)
    rad = radius_km if radius_km is not None else buf
    graph: RoutingGraph | None = None
    bbox: tuple[float, float, float, float] | None = None
    for _ in range(max(1, max_rounds)):
        bbox = loop_bbox(anchor, rad) if (is_loop and anchor is not None) else corridor_bbox(points, buf)
        graph = build_graph(bbox)
        ok, planned = plan(graph)
        if ok and not should_widen(planned, bbox):
            return graph, bbox, "ok"
        buf *= _WIDEN_FACTOR
        rad *= _WIDEN_FACTOR
    assert graph is not None and bbox is not None  # max_rounds≥1 必跑过
    return graph, bbox, "corridor-limited"