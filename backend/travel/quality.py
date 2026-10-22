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
# 采样步长：只影响"面/线的比例型"信号（绿意、水域、负面），这些是**面积比**，实测对步长
# 不敏感（30m→400m 绿 0.142↔0.135、水 0.129↔0.135）。取 60m：仍≤邻近阈值 100m，
# 保证"沿途是否沿水"这类判定不会整片漏掉，同时把采样点数压到 30m 的一半。
# （观景点不走比例，改数独立要素，故与步长无关——见 score_scenery。）
_SAMPLE_STEP_M = 60.0
_MAX_SAMPLES = 4000
_NEAR_WATER_M = 100.0
_NEAR_VIEWPOINT_M = 100.0
_NEAR_NEGATIVE_M = 100.0
_GREEN_FULL = 0.80          # 绿化率满值
_PROTECTED_FULL = 0.50
_WATER_FULL = 0.50
# 观景点满值：单位是"**独立观景点个数 / km**"（不是旧的"邻近采样点数/km"）。
# 0.5 = 每 2km 一个观景点即满分——骑行线能频繁看到打卡点已经很可观了。
_VIEWPOINT_PER_KM_FULL = 0.5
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

def _feature_bbox(f: dict) -> tuple[float, float, float, float]:
    """要素外接框 ``(south, west, north, east)``（点退化成零面积框）。"""
    c = f["c"]
    if f["k"] == "point":
        return (float(c[1]), float(c[0]), float(c[1]), float(c[0]))
    lats = [p[1] for p in c]
    lngs = [p[0] for p in c]
    return (min(lats), min(lngs), max(lats), max(lngs))


_EMPTY_IDS: list[int] = []


class _FeatureGrid:
    """要素外接框空间网格：把"每个采样点 × 全部要素"换成"每个点只查自己格子里的候选"。

    没有它时 `score_scenery` 是双重循环：成都 89km 骑行线 **2967 个采样点 × 4514 个面要素**
    = 1260 万次环测试，再加 280 万次水系折线测距，实测 11.4s。而这些判定里 99.9% 是白做
    ——每个采样点真正落在其外接框内的要素平均只有 **3.4 个**（全量 5573）。

    正确性：``pad_deg`` 取≥最大邻近阈值（100m）→ 任何一个"距要素 ≤ 阈值"的点，必然落在那
    个要素**按阈值膨胀后的框**内；而框覆盖到的每个格子都塞了这个要素的编号，故查点自身所在
    格子一定能取到它。结果与逐要素全扫描**逐位一致**。
    """

    __slots__ = ("_cell", "_buckets")

    def __init__(self, features: list[dict], pad_deg: float, cell_deg: float = 0.005) -> None:
        self._cell = cell_deg
        buckets: dict[tuple[int, int], list[int]] = {}
        for i, f in enumerate(features):
            s, w, n, e = _feature_bbox(f)
            s -= pad_deg
            w -= pad_deg
            n += pad_deg
            e += pad_deg
            for cy in range(math.floor(s / cell_deg), math.floor(n / cell_deg) + 1):
                for cx in range(math.floor(w / cell_deg), math.floor(e / cell_deg) + 1):
                    buckets.setdefault((cy, cx), []).append(i)
        self._buckets = buckets

    def near(self, lat: float, lng: float) -> list[int]:
        c = self._cell
        return self._buckets.get((math.floor(lat / c), math.floor(lng / c)), _EMPTY_IDS)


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


def _feature_dist_route_m(f: dict, route_lnglat: list, ring_samples: int) -> tuple[float, tuple[float, float]]:
    """要素到路线折线的**最短距离**（米）+ 取到该距离的锚点 ``(lng, lat)``。

    - 点：直接测。
    - 面：环上均匀取 ``ring_samples`` 个顶点，取离路线最近的那个（用质心会落到凹形之外）。
    - 线：折线顶点（河流/道路这类线要素的顶点足够密）。

    与 `key_spots` 同一套口径，抽出来给"沿途关键点"和"观景点邻近判定"共用。
    """
    c = f["c"]
    if f["k"] == "point":
        lng, lat = float(c[0]), float(c[1])
        return _min_dist_to_polyline_m(lat, lng, route_lnglat), (lng, lat)
    verts = c if f["k"] == "line" else c[:: max(1, len(c) // ring_samples)]
    best_d, best = math.inf, (float(c[0][0]), float(c[0][1])) if c else (0.0, 0.0)
    for p in verts:
        d = _min_dist_to_polyline_m(p[1], p[0], route_lnglat)
        if d < best_d:
            best_d, best = d, (float(p[0]), float(p[1]))
    return best_d, best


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
    # 按类别建索引 → 编号。下面按采样点查网格时，拿到的编号直接查这几张表就知道要跑哪种判定。
    green_rings: dict[int, list] = {}
    prot_rings: dict[int, list] = {}
    water_rings: dict[int, list] = {}
    water_lines: dict[int, list] = {}
    vp_ids: list[int] = []          # 观景点：单独走"独立要素计数"，见下
    neg_rings: dict[int, list] = {}
    neg_lines: dict[int, list] = {}
    neg_points: dict[int, tuple[float, float]] = {}
    for i, f in enumerate(feats):
        cat, kind, grp = f["cat"], f["k"], f["g"]
        if kind == "area":
            ring = [(p[1], p[0]) for p in f["c"]]
            if cat in _GREEN_CATS:
                green_rings[i] = ring
            elif cat in _PROTECTED_CATS:
                prot_rings[i] = ring
            elif cat in _WATER_AREA_CATS:
                water_rings[i] = ring
            elif grp == "negative":
                neg_rings[i] = ring
        else:
            if cat in _WATER_LINE_CATS and kind == "line":
                water_lines[i] = f["c"]
            elif grp == "negative" and kind == "line":
                neg_lines[i] = f["c"]
            elif grp == "negative" and kind == "point":
                neg_points[i] = (f["c"][1], f["c"][0])
        if cat in _VIEWPOINT_CATS:
            vp_ids.append(i)

    # 网格的膨胀量取所有邻近阈值里最大的那个（现在是 100m），保证"点→候选"不漏。
    grid = _FeatureGrid(feats, max(_NEAR_WATER_M, _NEAR_VIEWPOINT_M, _NEAR_NEGATIVE_M) / _M_PER_DEG)

    samples = _resample(coords, _SAMPLE_STEP_M)
    if not samples:
        return None, {"reason": "no_samples"}
    total_km = samples[-1][2] / 1000.0
    ng = nprot = nw = nneg = 0
    # 观景点**不按采样点数**计，而是记下"被碰到的独立要素"再精确复核（见下）。
    vp_touched: set[int] = set()
    vp_wide = _NEAR_VIEWPOINT_M + _SAMPLE_STEP_M  # 粗筛放宽半格/一格，保证不漏
    for lat, lng, _d in samples:
        # 每类**每个采样点只记一次**（与旧的 `any(...)` 同语义）：一条线同时贴着两条河、
        # 或落在重叠的两个公园里，都只算"这个点在绿意里"一次。命中即置位，但别 break
        # ——后面还有观景点要粗筛。
        hit_g = hit_p = hit_wa = hit_wl = hit_na = hit_nl = hit_np = False
        for i in grid.near(lat, lng):
            ring = green_rings.get(i)
            if ring is not None:
                if not hit_g and _point_in_ring(ring, lat, lng):
                    hit_g = True
                continue
            ring = prot_rings.get(i)
            if ring is not None:
                if not hit_p and _point_in_ring(ring, lat, lng):
                    hit_p = True
                continue
            ring = water_rings.get(i)
            if ring is not None:
                if not hit_wa and _point_in_ring(ring, lat, lng):
                    hit_wa = True
                continue
            ln = water_lines.get(i)
            if ln is not None:
                if not hit_wl and _min_dist_to_polyline_m(lat, lng, ln) <= _NEAR_WATER_M:
                    hit_wl = True
                continue
            ring = neg_rings.get(i)
            if ring is not None:
                if not hit_na and _point_in_ring(ring, lat, lng):
                    hit_na = True
                continue
            ln = neg_lines.get(i)
            if ln is not None:
                if not hit_nl and _min_dist_to_polyline_m(lat, lng, ln) <= _NEAR_NEGATIVE_M:
                    hit_nl = True
                continue
            pt = neg_points.get(i)
            if pt is not None:
                if not hit_np and haversine_km(lat, lng, pt[0], pt[1]) * 1000.0 <= _NEAR_NEGATIVE_M:
                    hit_np = True
                continue
            # 剩下的只可能是观景点：粗筛（放宽）命中的先记账，循环后统一精算。
            if i in vp_touched:
                continue
            f = feats[i]
            if f["k"] == "point":
                pt = (float(f["c"][1]), float(f["c"][0]))
                if haversine_km(lat, lng, pt[0], pt[1]) * 1000.0 <= vp_wide:
                    vp_touched.add(i)
            else:
                geom = [(p[1], p[0]) for p in f["c"]] if f["k"] == "area" else f["c"]
                if _min_dist_to_polyline_m(lat, lng, geom) <= vp_wide:
                    vp_touched.add(i)
        ng += hit_g
        nprot += hit_p
        nw += hit_wa or hit_wl
        nneg += hit_na or hit_nl or hit_np

    # 观景点：**数独立要素**（每 km 几个），而不是"落在 100m 内的采样点数"——后者随采样密度
    # 线性缩放（实测 30m→150m 时 0.270→0.067，掉 4 倍），根本不是路线的客观属性。粗筛只放宽
    # 到 100m+步长，这里对这几个候选按**原始折线**精确复核，结果与采样步长无关。
    if vp_touched:
        vp_near = sum(
            1 for i in vp_touched
            if _feature_dist_route_m(feats[i], coords, _SPOT_RING_SAMPLES)[0] <= _NEAR_VIEWPOINT_M
        )
    else:
        vp_near = 0

    N = len(samples)
    green_r, prot_r, water_r, neg_r = ng / N, nprot / N, nw / N, nneg / N
    vp_per_km = vp_near / max(total_km, 0.1)
    # 归一子信号加权（绿意为主干；水域/观景点/保护区加成；负面扣分）。
    raw = (0.45 * _norm01(green_r, _GREEN_FULL)
           + 0.25 * _norm01(water_r, _WATER_FULL)
           + 0.15 * _norm01(vp_per_km, _VIEWPOINT_PER_KM_FULL)
           + 0.15 * _norm01(prot_r, _PROTECTED_FULL))
    score = _clamp(5.0 * raw - 1.5 * _norm01(neg_r, _NEGATIVE_FULL), 0.0, 5.0)
    return score, {
        "green_ratio": round(green_r, 3), "protected_ratio": round(prot_r, 3),
        "water_ratio": round(water_r, 3), "viewpoint_per_km": round(vp_per_km, 3),
        "viewpoint_count": vp_near,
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
        # 锚点取**段起点**（进入这条街的位置）而非中点：标在中点读起来像"这一段路中间
        # 有个地方叫人民南路"，标在起点才是"从这里开始走人民南路"，骑手更容易对上转向。
        out.append((name, cat, length, coords[i]))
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
    # 先按类别/是否有名筛出候选，再拿它们（而不是全区要素）建网格：景点通常只有百来个，
    # 网格极小，且避免了"对几千个无关要素各算一次测距"（与 score_scenery 同一套打法）。
    pool = [
        f for f in sidecar.features_in(s - pad, w - pad, n + pad, e + pad)
        if f.get("n") and f.get("g") == "scenery" and f.get("cat") in _VIEWPOINT_CATS
        and f["k"] in ("point", "area", "line")
    ]
    cands: list[tuple[float, dict]] = []
    for f in pool:
        d, (lng, lat) = _feature_dist_route_m(f, route, _SPOT_RING_SAMPLES)
        if d <= _SPOT_MAX_DIST_M:
            cands.append((d, {"kind": "spot", "name": f["n"], "category": f["cat"],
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
