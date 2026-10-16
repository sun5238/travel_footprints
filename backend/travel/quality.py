"""骑行路线质量评分（1–5 星，越高越推荐）。

四个维度各 0–5，按权重合成总分；缺数据的维度**剔除并重归一权重**（不拉低总分）。

① 路权与安全    —— 边 ``safety`` 码（pack v2；旧包全 0 → 该维度剔除）
② 路面质量      —— 边 ``surface`` 码
③ 风景与环境    —— POI 侧车（公园/林/水/保护区/观景点 + 负面）沿路线聚合
④ 连续性与舒适度 —— 类别切换 / 静噪切换 / 路面粗糙占比（+ 可选高程爬升罚）

纯函数，仅依赖 ``routing`` / ``poi_sidecar`` 的既有工具；不碰栅格。

（不含「沿途补给与设施」——OSM 的 amenity/shop POI 国内覆盖差、无参考价值。）
"""

from __future__ import annotations

import math
from typing import Any

from .poi_sidecar import PoiSidecar
from .routing import (
    RouteEdge,
    RoutingGraph,
    _QUIET_CATS,
    _coord_index,
    _edges_between,
    _point_in_ring,
    _point_seg_dist2,
    haversine_km,
)

# ---- 维度权重 / 标签（和为 1；可调）----
_DIM_WEIGHTS: dict[str, float] = {
    "safety": 0.35, "scenery": 0.25, "surface": 0.20, "comfort": 0.20,
}
_DIM_LABELS: dict[str, str] = {
    "safety": "路权与安全", "surface": "路面质量",
    "scenery": "风景与环境", "comfort": "连续性与舒适度",
}

# ---- 风景与环境参数 ----
_SAMPLE_STEP_M = 30.0
_MAX_SAMPLES = 4000
_NEAR_WATER_M = 100.0
_NEAR_VIEWPOINT_M = 100.0
_NEAR_NEGATIVE_M = 100.0
_GREEN_FULL = 0.80          # 绿化率满值
_PROTECTED_FULL = 0.50
_WATER_FULL = 0.50
_VIEWPOINT_PER_KM_FULL = 2.0
_NEGATIVE_FULL = 0.30
_M_PER_DEG = 111000.0       # 经纬近似换算（区域尺度够用）

_GREEN_CATS = frozenset({"park", "nature_reserve", "garden", "forest", "wood",
                         "grass", "meadow", "scrub", "grassland"})
_PROTECTED_CATS = frozenset({"protected_area"})
_WATER_AREA_CATS = frozenset({"water"})
_WATER_LINE_CATS = frozenset({"river", "canal", "stream"})
_VIEWPOINT_CATS = frozenset({"viewpoint", "attraction", "peak", "historic"})


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def _norm01(ratio: float, full: float) -> float:
    """比例 → 0–1（full 处到顶）。"""
    if full <= 0:
        return 0.0
    return _clamp(ratio / full, 0.0, 1.0)


# ---------- ① / ② 按边码距离加权 ----------

def edges_along_route(graph: RoutingGraph, coords: list) -> list[tuple[RouteEdge, float]]:
    """路线折线（[[lng,lat],...]）→ 命中的边序列 ``[(edge, distance_m), ...]``。

    坐标反查节点（``_coord_index``）后取相邻节点间边；手绘/覆盖段反查不到则跳过。
    """
    idx = _coord_index(graph)
    out: list[tuple[RouteEdge, float]] = []
    for i in range(len(coords) - 1):
        a = idx.get((coords[i][1], coords[i][0]))
        b = idx.get((coords[i + 1][1], coords[i + 1][0]))
        if a is None or b is None:
            continue
        e = _edges_between(graph, a, b)
        if e is not None:
            out.append((e, e.distance_m))
    return out


def score_by_code(edges: list[tuple[RouteEdge, float]], attr: str) -> tuple[float | None, dict]:
    """按边属性码（safety / surface）距离加权平均；全未知 → None。"""
    known = [(getattr(e, attr), d) for e, d in edges if getattr(e, attr) > 0]
    total_km = round(sum(d for _, d in edges) / 1000.0, 1)
    if not known or total_km <= 0:
        return None, {"known_km": 0.0, "total_km": total_km, "histogram": {}}
    kk = sum(d for _, d in known)
    score = sum(code * d for code, d in known) / kk
    hist: dict[str, float] = {}
    for code, d in known:
        hist[str(code)] = round(hist.get(str(code), 0.0) + d / 1000.0, 1)
    return score, {"known_km": round(kk / 1000.0, 1), "total_km": total_km, "histogram": hist}


# ---------- ③ 风景与环境 ----------

def _resample(coords: list, step_m: float) -> list[tuple[float, float, float]]:
    """沿折线等距重采样 → ``[(lat, lng, dist_m), ...]``（含起点）。"""
    out: list[tuple[float, float, float]] = []
    if len(coords) < 2:
        return out
    out.append((coords[0][1], coords[0][0], 0.0))
    prev = (coords[0][1], coords[0][0])
    acc = 0.0
    nxt = step_m
    for i in range(1, len(coords)):
        cur = (coords[i][1], coords[i][0])
        seg = haversine_km(prev[0], prev[1], cur[0], cur[1]) * 1000.0
        if seg > 0:
            while nxt <= acc + seg:
                frac = (nxt - acc) / seg
                out.append((prev[0] + (cur[0] - prev[0]) * frac,
                            prev[1] + (cur[1] - prev[1]) * frac, nxt))
                if len(out) >= _MAX_SAMPLES:
                    return out
                nxt += step_m
            acc += seg
        prev = cur
    return out


def _min_dist_to_polyline_m(lat: float, lng: float, pts_lnglat: list) -> float:
    """点到折线最近距离（米，经纬近似）。"""
    p = (lng, lat)
    best = math.inf
    for i in range(len(pts_lnglat) - 1):
        d2 = _point_seg_dist2(p, pts_lnglat[i], pts_lnglat[i + 1])
        if d2 < best:
            best = d2
    return math.sqrt(best) * _M_PER_DEG if best < math.inf else math.inf


def score_scenery(coords: list, sidecar: PoiSidecar | None) -> tuple[float | None, dict]:
    """风景与环境 0–5。缺侧车 / 未覆盖 → None（维度剔除）。"""
    if sidecar is None:
        return None, {"reason": "no_sidecar"}
    if len(coords) < 2:
        return None, {"reason": "no_coords"}
    lngs = [c[0] for c in coords]
    lats = [c[1] for c in coords]
    s, w, n, e = min(lats), min(lngs), max(lats), max(lngs)
    if not sidecar.aligned_with((s, w, n, e)):
        return None, {"reason": "not_covered"}
    pad = _NEAR_WATER_M / _M_PER_DEG
    feats = sidecar.features_in(s - pad, w - pad, n + pad, e + pad)
    # 预处理：把坐标换成判定/测距用的形态
    green_rings = [(f, [(p[1], p[0]) for p in f["c"]]) for f in feats
                   if f["cat"] in _GREEN_CATS and f["k"] == "area"]
    prot_rings = [(f, [(p[1], p[0]) for p in f["c"]]) for f in feats
                  if f["cat"] in _PROTECTED_CATS and f["k"] == "area"]
    water_rings = [(f, [(p[1], p[0]) for p in f["c"]]) for f in feats
                   if f["cat"] in _WATER_AREA_CATS and f["k"] == "area"]
    water_lines = [f["c"] for f in feats if f["cat"] in _WATER_LINE_CATS and f["k"] == "line"]
    vp_feats = [f for f in feats if f["cat"] in _VIEWPOINT_CATS]
    vp_areas = [[(p[1], p[0]) for p in f["c"]] for f in vp_feats if f["k"] == "area"]
    vp_lines = [f["c"] for f in vp_feats if f["k"] == "line"]
    vp_points = [(f["c"][1], f["c"][0]) for f in vp_feats if f["k"] == "point"]
    neg_areas = [[(p[1], p[0]) for p in f["c"]] for f in feats
                 if f["g"] == "negative" and f["k"] == "area"]
    neg_lines = [f["c"] for f in feats if f["g"] == "negative" and f["k"] == "line"]
    neg_points = [(f["c"][1], f["c"][0]) for f in feats
                  if f["g"] == "negative" and f["k"] == "point"]

    samples = _resample(coords, _SAMPLE_STEP_M)
    if not samples:
        return None, {"reason": "no_samples"}
    total_km = samples[-1][2] / 1000.0
    ng = nprot = nw = nv = nneg = 0
    for lat, lng, _d in samples:
        if any(_point_in_ring(ring, lat, lng) for _f, ring in green_rings):
            ng += 1
        if any(_point_in_ring(ring, lat, lng) for _f, ring in prot_rings):
            nprot += 1
        if any(_point_in_ring(ring, lat, lng) for _f, ring in water_rings) or \
                any(_min_dist_to_polyline_m(lat, lng, ln) <= _NEAR_WATER_M for ln in water_lines):
            nw += 1
        if (any(_point_in_ring(ring, lat, lng) for ring in vp_areas)
                or any(_min_dist_to_polyline_m(lat, lng, ln) <= _NEAR_VIEWPOINT_M for ln in vp_lines)
                or any(haversine_km(lat, lng, plat, plng) * 1000.0 <= _NEAR_VIEWPOINT_M
                       for plat, plng in vp_points)):
            nv += 1
        if (any(_point_in_ring(ring, lat, lng) for ring in neg_areas)
                or any(_min_dist_to_polyline_m(lat, lng, ln) <= _NEAR_NEGATIVE_M for ln in neg_lines)
                or any(haversine_km(lat, lng, plat, plng) * 1000.0 <= _NEAR_NEGATIVE_M
                       for plat, plng in neg_points)):
            nneg += 1

    N = len(samples)
    green_r, prot_r, water_r, neg_r = ng / N, nprot / N, nw / N, nneg / N
    vp_per_km = nv / max(total_km, 0.1)
    # 归一子信号加权（绿意为主干；水域/观景点/保护区加成；负面扣分）。
    raw = (0.45 * _norm01(green_r, _GREEN_FULL)
           + 0.25 * _norm01(water_r, _WATER_FULL)
           + 0.15 * _norm01(vp_per_km, _VIEWPOINT_PER_KM_FULL)
           + 0.15 * _norm01(prot_r, _PROTECTED_FULL))
    score = _clamp(5.0 * raw - 1.5 * _norm01(neg_r, _NEGATIVE_FULL), 0.0, 5.0)
    return score, {
        "green_ratio": round(green_r, 3), "protected_ratio": round(prot_r, 3),
        "water_ratio": round(water_r, 3), "viewpoint_per_km": round(vp_per_km, 3),
        "negative_ratio": round(neg_r, 3), "total_km": round(total_km, 1),
    }


# ---------- ④ 连续性与舒适度 ----------

def score_comfort(edges: list[tuple[RouteEdge, float]], elevation: dict | None = None) -> tuple[float | None, dict]:
    """连续性与舒适度 0–5：类别切换越少越连续；粗糙路面占比越低越舒适。"""
    if not edges:
        return None, {}
    total_km = sum(d for _, d in edges) / 1000.0
    if total_km <= 0:
        return None, {}
    switches = quiet_sw = 0
    for i in range(1, len(edges)):
        c0, c1 = edges[i - 1][0].category, edges[i][0].category
        if c0 != c1:
            switches += 1
            if (c0 in _QUIET_CATS) != (c1 in _QUIET_CATS):
                quiet_sw += 1
    cont5 = _clamp(5 - 2.5 * (switches / total_km) - 2.0 * (quiet_sw / total_km), 0.0, 5.0)

    known = [(e.surface, d) for e, d in edges if e.surface > 0]
    surf5: float | None = None
    if known:
        kk = sum(d for _, d in known)
        rough = sum(d for sc, d in known if sc <= 2)
        if kk > 0:
            surf5 = _clamp(5 - 5 * (rough / kk), 0.0, 5.0)
    base = 0.6 * cont5 + 0.4 * (surf5 if surf5 is not None else cont5)

    penalty = 0.0
    if elevation and elevation.get("ascent_m"):
        penalty = _clamp((elevation["ascent_m"] / total_km - 10) / 10, 0.0, 2.0)
    return _clamp(base - penalty, 0.0, 5.0), {
        "switches_per_km": round(switches / total_km, 2),
        "quiet_switches_per_km": round(quiet_sw / total_km, 2),
        "total_km": round(total_km, 1),
    }


# ---------- 合成 ----------

def combine(dims: dict[str, tuple[float | None, dict]]) -> dict:
    """四维 → 总分 + 星级。缺维度剔除、权重重归一；星级 = round(总分)∈[1,5]。"""
    out_dims: dict[str, Any] = {}
    avail: dict[str, float] = {}
    for k, (v, detail) in dims.items():
        out_dims[k] = {
            "score": round(v, 2) if v is not None else None,
            "weight": _DIM_WEIGHTS[k],
            "available": v is not None,
            "detail": detail,
        }
        if v is not None:
            avail[k] = v
    full = sum(_DIM_WEIGHTS.values())
    if not avail:
        return {"stars": None, "overall": None, "confidence": 0.0,
                "dimensions": out_dims, "labels": _DIM_LABELS, "notes": ["无可用评分数据"]}
    wsum = sum(_DIM_WEIGHTS[k] for k in avail)
    overall = sum(_DIM_WEIGHTS[k] * v for k, v in avail.items()) / wsum
    confidence = wsum / full
    notes: list[str] = []
    if "safety" not in avail and "surface" not in avail:
        notes.append("路网包缺路面/路权属性，①②维度未计入（重建区域包后可用）")
    if "scenery" not in avail:
        notes.append("缺 POI 侧车数据或未覆盖本路线，③风景维度未计入")
    return {
        "stars": max(1, min(5, int(round(overall)))),
        "overall": round(overall, 2),
        "confidence": round(confidence, 2),
        "dimensions": out_dims,
        "labels": _DIM_LABELS,
        "notes": notes,
    }


def score_route(
    graph: RoutingGraph,
    coords: list,
    sidecar: PoiSidecar | None = None,
    *,
    elevation: dict | None = None,
) -> dict:
    """路线折线 → 质量评分（四维 + 总分）。"""
    edges = edges_along_route(graph, coords)
    dims = {
        "safety": score_by_code(edges, "safety"),
        "surface": score_by_code(edges, "surface"),
        "scenery": score_scenery(coords, sidecar),
        "comfort": score_comfort(edges, elevation),
    }
    return combine(dims)