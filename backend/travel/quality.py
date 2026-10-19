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

# ---------- 沿途关键点（**仅供地图标注**；不参与评分，也不进 confidence） ----------
#
# 目标：一眼读出路线骨架（走的是哪几条街）+ 沿线值得停的一两个景点。
# 用户的硬约束是"只要关键信息、不要凌乱"，所以这里**三层**收口：类别门槛 + 加权排序、
# 同名只留最长段、总条数上限。宁可少标几个，也不铺满。

# 街道重要度：既是**门槛**（不在这张表里的类别根本不标——residential/service/path 之流是
# "毛细血管"，标出来只会糊满地图），也是排序**权重**。
#
# 刻意不用"纯等级排序"：那样一条 339m 的 trunk 碎段会盖过 5km 的次干道，而"路线骨架"
# 显然是被走得最长的那几条。`长度 × 权重`用一个数同时表达"重要且长"。
_ROAD_WEIGHT: dict[str, float] = {
    "motorway": 2.0, "trunk": 2.0, "primary": 1.6,
    "secondary": 1.3, "tertiary": 1.0, "cycleway": 0.9,
}
_ROAD_MIN_LEN_M = 500.0     # 太短的一段不值得标（339m 那种碎段要挡掉）
_KEY_ROAD_LIMIT = 3
_KEY_SPOT_LIMIT = 2
_SPOT_MAX_DIST_M = 1500.0   # 离路线太远的算不上"沿线"
_SPOT_MIN_GAP_M = 800.0     # 相邻入选景点的最小间距，免得两个标签挤成一团
_SPOT_RING_SAMPLES = 16     # 面要素按环采样测距，控住成本
_SPOT_ROUTE_STEP_M = 200.0  # 测距前先重采样路线，别拿两千多个顶点逐一比对


def _road_runs(coords: list, graph: RoutingGraph) -> list[tuple[str, str, float, list]]:
    """沿路线逐边取路名，合并**连续同名**的段 → ``[(name, category, length_m, anchor), …]``。

    路线折线的顶点**就是图的路径节点**（见 ``routing.plan_route`` 的 seg_coords），所以
    "这段属于哪条街"是**精确**的——用 ``_coord_index`` 反查节点，再 ``_edges_between``
    取那条边，跟 ``route_time_min`` 是同一个姿势，不需要最近邻匹配。
    """
    idx = _coord_index(graph)
    out: list[tuple[str, str, float, list]] = []
    i, n = 0, len(coords)

    def _edge_at(k: int):
        a = idx.get((coords[k][1], coords[k][0]))
        b = idx.get((coords[k + 1][1], coords[k + 1][0]))
        return None if a is None or b is None else _edges_between(graph, a, b)

    while i < n - 1:
        e = _edge_at(i)
        name = e.name if e is not None else None
        if not name:
            i += 1  # 无名段 → 断开，不算作某条街的一部分
            continue
        j, length, cats = i + 1, e.distance_m, [e.category]
        while j < n - 1:
            e2 = _edge_at(j)
            if e2 is None or e2.name != name:
                break
            length += e2.distance_m
            cats.append(e2.category)
            j += 1
        # 代表类别取这段里权重最高的一类（一条街可能 secondary/tertiary 混排）
        cat = max(cats, key=lambda c: _ROAD_WEIGHT.get(c, 0.0))
        out.append((name, cat, length, coords[(i + j) // 2]))  # 锚点取段中点，必在线上
        i = j
    return out


def key_roads(
    coords: list, graph: RoutingGraph | None, *, limit: int = _KEY_ROAD_LIMIT
) -> list[dict]:
    """沿线的**主要街道**段（按 `长度 × 类别权重` 排序，同名只留最长的一段）。"""
    if graph is None or len(coords) < 2:
        return []
    # 同名多段（中途离开又回来）只保留最长的一段，避免同一条街标两三遍
    best: dict[str, tuple[str, str, float, list]] = {}
    for run in _road_runs(coords, graph):
        name, cat, length, anchor = run
        if cat not in _ROAD_WEIGHT or length < _ROAD_MIN_LEN_M:
            continue
        if name not in best or length > best[name][2]:
            best[name] = run
    ranked = sorted(best.values(), key=lambda r: -(r[2] * _ROAD_WEIGHT[r[1]]))
    return [
        {"kind": "road", "name": name, "category": cat,
         "lat": round(anchor[1], 6), "lng": round(anchor[0], 6), "length_m": round(length)}
        for name, cat, length, anchor in ranked[:limit]
    ]


def key_spots(
    coords: list, sidecar: PoiSidecar | None, *, limit: int = _KEY_SPOT_LIMIT
) -> list[dict]:
    """沿线的**地标景点**（观景台/景区/山峰），按离路线的距离排序取前几个。

    数据是**侧车里现成的**（风景维度③本来就在用），不额外抽任何东西。
    """
    if sidecar is None or len(coords) < 2:
        return []
    lngs = [c[0] for c in coords]
    lats = [c[1] for c in coords]
    s, w, n, e = min(lats), min(lngs), max(lats), max(lngs)
    if not sidecar.aligned_with((s, w, n, e)):
        return []
    # 测距前把路线重采样一档：`_min_dist_to_polyline_m` 是"矿工点 × 全折线"，拿两千多个
    # 顶点去比，乘以面要素的环采样数会白烧几百毫秒。1500m 量级的邻近判定不需要那个精度。
    route = [[lng, lat] for lat, lng, _d in _resample(coords, _SPOT_ROUTE_STEP_M)] or coords
    pad = _SPOT_MAX_DIST_M / _M_PER_DEG
    cands: list[tuple[float, dict]] = []
    for f in sidecar.features_in(s - pad, w - pad, n + pad, e + pad):
        name = f.get("n")
        if not name or f.get("g") != "scenery" or f.get("cat") not in _VIEWPOINT_CATS:
            continue
        if f["k"] == "point":
            lng, lat = float(f["c"][0]), float(f["c"][1])
            d = _min_dist_to_polyline_m(lat, lng, route)
        elif f["k"] == "area" and len(f["c"]) >= 2:
            # 面要素：按环采样取**离路线最近的那个顶点**当锚点（用质心可能落在凹形之外）
            ring = f["c"]
            step = max(1, len(ring) // _SPOT_RING_SAMPLES)
            cand: tuple[float, float, float] | None = None  # (距离, lng, lat)
            for v in ring[::step]:
                dv = _min_dist_to_polyline_m(v[1], v[0], route)
                if cand is None or dv < cand[0]:
                    cand = (dv, float(v[0]), float(v[1]))
            if cand is None:
                continue
            d, lng, lat = cand
        else:
            continue
        if d <= _SPOT_MAX_DIST_M:
            cands.append((d, {"kind": "spot", "name": name, "category": f["cat"],
                              "lat": round(lat, 6), "lng": round(lng, 6), "dist_m": round(d)}))
    cands.sort(key=lambda t: t[0])
    # 最小间距：景区和它里面的那座桥/那个观景台往往只隔一两百米，两个标签会叠在一起。
    # 按距离近的优先入选，与已选点太近的跳过。
    picked: list[dict] = []
    for _d, c in cands:
        if any(haversine_km(c["lat"], c["lng"], p["lat"], p["lng"]) * 1000.0 < _SPOT_MIN_GAP_M
               for p in picked):
            continue
        picked.append(c)
        if len(picked) >= limit:
            break
    return picked


def key_landmarks(
    coords: list,
    graph: RoutingGraph | None = None,
    sidecar: PoiSidecar | None = None,
    *,
    road_limit: int = _KEY_ROAD_LIMIT,
    spot_limit: int = _KEY_SPOT_LIMIT,
) -> list[dict]:
    """沿途关键点 = 主要街道段 + 地标景点（供地图标注）。

    排序上街道在前（路线骨架），景点在后。**任何一步失败都只返回已有的部分**——
    标注是锦上添花，绝不能把剖面/评分主流程带崩。
    """
    roads: list[dict] = []
    spots: list[dict] = []
    try:
        roads = key_roads(coords, graph, limit=road_limit)
    except Exception:  # noqa: BLE001
        roads = []
    try:
        spots = key_spots(coords, sidecar, limit=spot_limit)
    except Exception:  # noqa: BLE001
        spots = []
    return roads + spots
