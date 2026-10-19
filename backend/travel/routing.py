"""M4 路书：进程内轻量路由（S2 纯函数）。

决策见 ADR-0008：运行时自建路由（自管边权 + A*），引擎抽象层可切 Valhalla。
本模块只依赖「路由图」结构（RoutingGraph），不依赖 pyrosm/osmium——那属于
PBF→路网构建工具切片（构建时可选在线，另行确认依赖）。
"""

from __future__ import annotations

import heapq
import json
import math
import struct
from array import array
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

# 类别基础系数（权重 = 距离km × 系数；系数越小越偏好）。
# None = 该模式禁行此类路（高速/主干道对骑行/徒步）。
_BASE_WEIGHT: dict[str, dict[str, float | None]] = {
    "driving": {
        "motorway": 0.7, "trunk": 0.9, "primary": 1.0, "secondary": 1.1,
        "tertiary": 1.2, "residential": 1.6, "service": 2.0, "cycleway": 3.0,
        "path": 4.0, "track": 3.0, "footway": 4.0,
    },
    "cycling": {
        # 主干道可当骑行直行：primary 权重别太高，否则 A* 宁绕园区内部小路也不走
        # 大道直行（天府大道案例原 primary 3.0 vs cycleway 0.5 差 6 倍，规划大段
        # 穿天府软件园）。cycleway 仍偏好（绿道基础语义），但园区 service/residential 罚重。
        # greenway 档在小路偏好上继续叠加，见 _PROFILE_CAT_MULT。
        # trunk（国道/快速路）= 可骑但不如 primary 舒适：给比 primary 略高的权重压一压，
        # 但仍可用——环湖/跨区经常只能靠国道闭合（黑龙滩南侧环即靠它）。motorway 仍禁行。
        "motorway": None, "trunk": 1.5, "primary": 1.4, "secondary": 1.2,
        "tertiary": 1.0, "residential": 1.15, "service": 1.5, "cycleway": 0.5,
        "path": 0.8, "track": 1.0, "footway": 0.9,
    },
    "walking": {
        "motorway": None, "trunk": None, "primary": None, "secondary": 1.6,
        "tertiary": 1.5, "residential": 1.0, "service": 1.2, "cycleway": 0.8,
        "path": 0.6, "track": 0.6, "footway": 0.5,
    },
}

# 档位系数（作用于类别之上）。未列出的类别不受影响。
_PROFILE_CAT_MULT: dict[str, dict[str, dict[str, float]]] = {
    "driving": {
        "balanced": {},
        "fast": {
            "motorway": 0.6, "trunk": 0.7, "secondary": 1.2, "tertiary": 1.2,
            "residential": 1.4,
        },
        "scenic": {
            # 时间制下高速的时间优势被放大，要"走风景"就得把高速罚得更重
            "motorway": 1.9, "trunk": 1.6, "secondary": 0.85, "tertiary": 0.85,
            "residential": 0.9,
        },
    },
    "cycling": {
        "balanced": {},
        "greenway": {
            # greenway 语义：仍偏好小路（cycleway/path/track 更轻），即使更长；
            # 只是 service/residential 不再叠得太偏，主干道不额外罚太重。
            "cycleway": 0.5, "path": 0.8, "track": 1.0, "secondary": 1.1, "primary": 1.1,
        },
        "fast": {
            "secondary": 0.8, "tertiary": 0.8, "residential": 0.85, "cycleway": 1.1,
        },
    },
    "walking": {
        "balanced": {},
        "offroad": {
            "path": 0.6, "track": 0.6, "residential": 1.3, "secondary": 1.4, "primary": 1.5,
        },
        "fast": {
            "residential": 0.8, "tertiary": 0.8, "service": 0.85, "path": 1.2,
        },
    },
}

# 按类别给「预计骑行/行驶速度（km/h）」。None = 该模式禁行此类路（与 _BASE_WEIGHT 的
# None 集合必须一致）。代价主项 = 里程/速度×60（分钟）——把第一目标从"最短加权距离"
# 换成"最省时"，再乘 _BASE_WEIGHT（安全/舒适偏好）× _PROFILE_CAT_MULT（档位）。
_SPEED_KMH: dict[str, dict[str, float | None]] = {
    "driving": {
        "motorway": 80, "trunk": 60, "primary": 50, "secondary": 40,
        "tertiary": 35, "residential": 25, "service": 15, "cycleway": 12,
        "path": 10, "track": 12, "footway": 8,
    },
    "cycling": {
        "motorway": None, "trunk": 12, "primary": 11, "secondary": 12,
        "tertiary": 14, "residential": 15, "service": 12, "cycleway": 18,
        "path": 14, "track": 12, "footway": 10,
    },
    "walking": {
        "motorway": None, "trunk": None, "primary": None, "secondary": 4,
        "tertiary": 4.5, "residential": 4.5, "service": 3.5, "cycleway": 4.5,
        "path": 4, "track": 3.5, "footway": 4.5,
    },
}

# 转弯惩罚（节点级，单位=分钟等價）：明显转向付固定代价（代理路口减速/等灯），
# 转角越大越贵（180° 掉头最贵）。对应"频繁换街道不如直线"。
_TURN_MIN_ANGLE_DEG = 20.0
_TURN_FLAT_MIN = 0.25
_TURN_ANGLE_MIN = 0.5  # 180° 时的角度相关项

# 连续性惩罚（节点级）：换道路类别付一次代价；"安静路(骑行道/步道/乡道) ↔ 机动车道"
# 之间切换额外加罚 → 长距离连续骑行走廊胜出，避免绿-红-绿来回横跳。
_SWITCH_FLAT_MIN = 0.25
_SWITCH_QUIET_EXTRA_MIN = 0.35
_QUIET_CATS = frozenset({"cycleway", "path", "footway", "track"})

# 启发式放大（加权 A*）：>1 → 更快、放弃最优性。
# 全局用 _HEUR_INFLATE 抑制"转弯/切换罚让下界变松 → 扩展爆炸"；备选(avoid)轮用更强的 _ALT_HEUR_INFLATE。
_HEUR_INFLATE = 1.5
_ALT_HEUR_INFLATE = 2.0

# 候选「性格」profile：每条 = 一套转角/切换权重（可扩展——往 _ALT_PROFILES 加键即多一条候选）。
# 候选之间**允许共用路段**：不做"已用边惩罚"，只在性格权重不同处自然分叉。
# 键沿用 profile 名以免一次性改穿 API/schema/前端（后续"档位"下线时再统一改名）。
_ALT_PROFILES: list[str] = ["fast", "straight", "greenway"]  # 省时 / 顺直 / 绿道连续
_PROFILE_TURN: dict[str, float] = {
    "balanced": 1.0, "fast": 0.9, "straight": 2.2, "greenway": 0.7,
}
_PROFILE_SWITCH: dict[str, float] = {
    "balanced": 1.0, "fast": 0.8, "straight": 1.0, "greenway": 2.0,
}
# A* 扩展状态数上限（兜底）：超过即放弃该次搜索（返回 None）。防病态图/惩罚极端时爆炸。
_MAX_ASTAR_EXPANSIONS = 1_500_000


class AStarBudgetExceeded(ValueError):
    """A* 扩展超预算（路线过长/惩罚极重）——与"不可达"区分，调用方据此**跳过**而非画直线。"""


def _heur_speed_kmh(mode: str, profile: str) -> float:
    """A* 启发式用的"最快可能有效速度"（km/h）：该 (模式,档位) 下
    有效速度 = 速度/(偏好×档位) 的最大值。据此算出的时间下界 ≤ 任何真实边代价 → h 可采纳；
    按档位分别取值（而非全局最大）可收紧 h、少扩展节点。"""
    speeds = _SPEED_KMH.get(mode, {})
    bias = _BASE_WEIGHT.get(mode, {})
    pmap = _PROFILE_CAT_MULT.get(mode, {}).get(profile, {})
    best = 1.0
    for cat, sp in speeds.items():
        if sp is None:
            continue
        b = bias.get(cat, 1.0) or 1.0
        pm = pmap.get(cat, 1.0) or 1.0
        best = max(best, sp / (b * pm))
    return best


def _heur_speed_for(mode: str, profile: str) -> float:
    """取 h 用速度；未知档位退回该模式所有档位的最大值（最乐观 → 仍可采纳）。"""
    per = _HEUR_SPEED.get(mode) or {}
    if profile in per:
        return per[profile]
    return max(per.values()) if per else 1.0


_HEUR_SPEED = {
    m: {
        p: _heur_speed_kmh(m, p)
        for p in set(_PROFILE_CAT_MULT.get(m, {})) | set(_ALT_PROFILES) | {"balanced"}
    }
    for m in _SPEED_KMH
}


class _CoordLookup:
    """(lat,lng) → 节点 id 反查（**复用吸附网格**，不再单独建一份大字典）。

    路线折线坐标就是节点坐标（浮点按位相等），故在坐标所在格里做精确匹配即可。
    多节点同坐标时返回先插入者（与原 setdefault 语义一致）。
    """

    __slots__ = ("_g",)

    def __init__(self, g: "RoutingGraph") -> None:
        self._g = g

    def get(self, key: tuple[float, float], default: Any = None) -> Any:
        lat, lng = key
        g = self._g
        grid = _snap_grid(g)
        cell = _SNAP_GRID_DEG
        for i in grid.get((int(lng // cell), int(lat // cell)), ()):
            if g._lat[i] == lat and g._lng[i] == lng:
                return g._ids[i]
        return default

    def __getitem__(self, key: tuple[float, float]) -> int:
        v = self.get(key, None)
        if v is None:
            raise KeyError(key)
        return v


def _coord_index(graph: "RoutingGraph") -> _CoordLookup:
    """坐标反查器（懒建缓存；底层用吸附网格，零额外字典）。"""
    idx = getattr(graph, "_coord_index", None)
    if idx is None:
        idx = _CoordLookup(graph)
        graph._coord_index = idx  # type: ignore[attr-defined]
    return idx


def route_time_min(graph: "RoutingGraph", coords: list, mode: str) -> float:
    """折线（[[lng,lat],...]）的**预估骑行时间**（分钟）：逐段按所属边类别速度累加。

    与实际选路的"代价"不同——这里只算物理时间（距离/速度），不含任何偏好/性格权重，
    即"这条线骑下来大概多久"。坐标反查不到边则跳过该段。
    """
    idx = _coord_index(graph)
    total = 0.0
    for i in range(len(coords) - 1):
        a = idx.get((coords[i][1], coords[i][0]))
        b = idx.get((coords[i + 1][1], coords[i + 1][0]))
        if a is None or b is None:
            continue
        e = _edges_between(graph, a, b)
        if e is None:
            continue
        sp = _SPEED_KMH.get(mode, {}).get(e.category)
        if sp:
            total += e.distance_m / 1000.0 / sp * 60.0
    return round(total, 1)


# 自驾「走风景多」：边中点在景点半径内则整体折扣
_POI_RADIUS_KM = 4.0
_POI_BONUS = 0.3  # 时间制下要压过"绕行的时间+转弯"，折扣需更强

_KM_PER_DEG = 111.0

# 备选路线：对"上一轮已用过的边"施加的权重乘子（非禁行，仍可走只是变贵）。
# 中等强度 + 调用方（store.alternate_routes）的距离护栏，避免后期轮次绕出畸形长线。
_AVOID_FACTOR = 3.0


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """两点大圆距离 km（GeoJSON 是 [lng, lat]，这里接 (lat, lng)）。"""
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dlat = p2 - p1
    dlng = math.radians(lng2 - lng1)
    a = math.sin(dlat / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlng / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


@dataclass(slots=True)
class RouteEdge:
    """一条有向边；无向路线建模为 A→B、B→A 两条。

    ``surface`` / ``safety`` 是**评分用**的紧凑码（0=未知，1..5 越大越好），
    不参与路由权重——路由仍只看 ``category``（见 ``_edge_cost``）。

    ``name`` 是 OSM 路名（无名字为 ``None``），**只用于标注**（"这段走的是哪条街"），
    不参与任何计算。CSR 里不直接存字符串：存的是去重名字表的下标。
    """

    target: int
    distance_m: float
    category: str
    surface: int = 0  # 路面质量码（0=未知；越大越好）
    safety: int = 0   # 路权与安全码（0=未知；越大越好）
    name: str | None = None  # OSM 路名；仅标注用


# 边类别 → 紧凑整数码（CSR 数组里存码，省内存；读回时还原成 str）。
_CAT_CODE: dict[str, int] = {
    "motorway": 1, "trunk": 2, "primary": 3, "secondary": 4, "tertiary": 5,
    "residential": 6, "service": 7, "cycleway": 8, "path": 9, "track": 10, "footway": 11,
}
_CODE_CAT: dict[int, str] = {v: k for k, v in _CAT_CODE.items()}


def graph_bbox(graph: "RoutingGraph") -> tuple[float, float, float, float]:
    """图的覆盖框 ``(south, west, north, east)``（按并列数组直接算，懒算+缓存）。"""
    bb = getattr(graph, "_bbox", None)
    if bb is None:
        lat, lng = graph._lat, graph._lng
        bb = (min(lat), min(lng), max(lat), max(lng)) if lat else (0.0, 0.0, 0.0, 0.0)
        graph._bbox = bb  # type: ignore[attr-defined]
    return bb


class _NodeView:
    """``graph.nodes`` 的 Mapping 外观：OSM id → (lat, lng)。"""

    __slots__ = ("_g",)

    def __init__(self, g: "RoutingGraph") -> None:
        self._g = g

    def __getitem__(self, nid: int) -> tuple[float, float]:
        i = self._g._id2idx[nid]
        return (self._g._lat[i], self._g._lng[i])

    def get(self, nid: int, default: Any = None) -> Any:
        i = self._g._id2idx.get(nid)
        return default if i is None else (self._g._lat[i], self._g._lng[i])

    def __contains__(self, nid: object) -> bool:
        return nid in self._g._id2idx

    def __len__(self) -> int:
        return len(self._g._id2idx)

    def __iter__(self):
        return iter(self._g._id2idx)

    def keys(self):
        return self._g._id2idx.keys()

    def items(self):
        g = self._g
        for nid, i in g._id2idx.items():
            yield nid, (g._lat[i], g._lng[i])

    def values(self):
        g = self._g
        for i in range(len(g._lat)):
            yield (g._lat[i], g._lng[i])


class _EdgeSeq:
    """某节点的出边序列（CSR 区间）；迭代**按需**构造 ``RouteEdge``（不常驻内存）。"""

    __slots__ = ("_g", "_s", "_e")

    def __init__(self, g: "RoutingGraph", s: int, e: int) -> None:
        self._g, self._s, self._e = g, s, e

    def __len__(self) -> int:
        return self._e - self._s

    def __iter__(self):
        g = self._g
        ids, tgt, dist, cat, surf, safe = g._ids, g._tgt, g._dist, g._cat, g._surf, g._safe
        nidx, names = g._name_idx, g._names
        for k in range(self._s, self._e):
            ni = nidx[k]
            yield RouteEdge(ids[tgt[k]], dist[k], _CODE_CAT[cat[k]], surf[k], safe[k],
                            names[ni] if ni >= 0 else None)

    def __getitem__(self, i):
        if isinstance(i, slice):
            return [self[j] for j in range(*i.indices(len(self)))]
        k = self._s + i
        if i < 0:
            k = self._e + i
        if k < self._s or k >= self._e:
            raise IndexError(i)
        g = self._g
        ni = g._name_idx[k]
        return RouteEdge(g._ids[g._tgt[k]], g._dist[k], _CODE_CAT[g._cat[k]], g._surf[k], g._safe[k],
                         g._names[ni] if ni >= 0 else None)


class _AdjView:
    """``graph.adj`` 的 Mapping 外观：OSM id → :class:`_EdgeSeq`。"""

    __slots__ = ("_g",)

    def __init__(self, g: "RoutingGraph") -> None:
        self._g = g

    def __getitem__(self, nid: int) -> _EdgeSeq:
        g = self._g
        g.finalize()  # 幂等：首次读取前把构建期桶压成 CSR
        i = g._id2idx.get(nid)
        if i is None:
            raise KeyError(nid)
        return _EdgeSeq(g, g._off[i], g._off[i + 1])

    def get(self, nid: int, default: Any = None) -> Any:
        g = self._g
        g.finalize()
        i = g._id2idx.get(nid)
        return default if i is None else _EdgeSeq(g, g._off[i], g._off[i + 1])

    def __contains__(self, nid: object) -> bool:
        return nid in self._g._id2idx

    def __len__(self) -> int:
        return len(self._g._id2idx)

    def items(self):
        g = self._g
        g.finalize()
        for nid, i in g._id2idx.items():
            yield nid, _EdgeSeq(g, g._off[i], g._off[i + 1])

    def values(self):
        g = self._g
        g.finalize()
        for i in range(len(g._off) - 1):
            yield _EdgeSeq(g, g._off[i], g._off[i + 1])


class RoutingGraph:
    """路网图（**CSR 并列数组**存储；百万节点级下图内存约为 dict-of-list 的 1/4）。

    节点：``_id2idx``（OSM id→紧凑下标）+ ``_ids``/``_lat``/``_lng``（并列数组）。
    边：``_tgt/_dist/_cat/_surf/_safe``（并列数组）+ ``_off``（每节点边区间，长度 n+1）。

    构建：``add_node`` / ``add_edge`` 追加到构建期桶 → 末尾 **``finalize()``** 压成 CSR。
    读取：``nodes`` / ``adj`` 是 Mapping 外观（与原 dict 姿势兼容）。
    """

    def __init__(self) -> None:
        self._id2idx: dict[int, int] = {}
        self._ids = array("q")   # 节点 OSM id（紧凑下标 → id）
        self._lat = array("d")
        self._lng = array("d")
        self._tgt = array("i")   # 边：目标**下标**（非 id，省内存）
        self._dist = array("f")
        self._cat = array("b")
        self._surf = array("b")
        self._safe = array("b")
        # 路名：CSR 里只存**去重名字表的下标**（-1 = 无名字），不存字符串。
        # 一条路会切成很多段，同名字高度重复，去重后表通常只有几千条。
        self._name_idx = array("i")
        self._names: list[str] = []
        self._name2idx: dict[str, int] = {}
        self._off = array("i", [0])
        self._buckets: list[list[tuple[int, float, int, int, int, int]]] | None = []  # 构建期临时
        self.nodes = _NodeView(self)
        self.adj = _AdjView(self)

    def add_node(self, nid: int, lat: float, lng: float) -> None:
        i = len(self._ids)
        self._id2idx[nid] = i
        self._ids.append(nid)
        self._lat.append(lat)
        self._lng.append(lng)
        assert self._buckets is not None
        self._buckets.append([])

    def _intern_name(self, name: str | None) -> int:
        """路名 → 去重表下标（无名字 → -1）。同一条路被切成很多段，靠这里去重。"""
        if not name:
            return -1
        i = self._name2idx.get(name)
        if i is None:
            i = len(self._names)
            self._names.append(name)
            self._name2idx[name] = i
        return i

    def add_edge(self, frm: int, edge: RouteEdge) -> None:
        if self._buckets is None:
            raise RuntimeError("图已 finalize，不能再加边")
        fi = self._id2idx.get(frm)
        ti = self._id2idx.get(edge.target)
        if fi is None or ti is None:
            return
        self._buckets[fi].append(
            (ti, edge.distance_m, _CAT_CODE[edge.category], edge.surface, edge.safety,
             self._intern_name(edge.name))
        )

    def finalize(self) -> None:
        """把构建期桶压成 CSR 并列数组，并释放桶（幂等）。"""
        if self._buckets is None:
            return
        tgt = array("i"); dist = array("f")
        cat = array("b"); surf = array("b"); safe = array("b"); nidx = array("i")
        off = array("i", [0])
        total = 0
        for b in self._buckets:
            for t, d, c, s, sf, ni in b:
                tgt.append(t); dist.append(d); cat.append(c); surf.append(s); safe.append(sf)
                nidx.append(ni)
            total += len(b)
            off.append(total)
        (self._tgt, self._dist, self._cat, self._surf, self._safe,
         self._name_idx, self._off) = tgt, dist, cat, surf, safe, nidx, off
        self._buckets = None


def _edge_cost(
    graph: RoutingGraph,
    frm: int,
    edge: RouteEdge,
    mode: str,
    profile: str,
    pois: list[tuple[float, float]] | None,
) -> float | None:
    base = _BASE_WEIGHT.get(mode, {}).get(edge.category)
    speed = _SPEED_KMH.get(mode, {}).get(edge.category)
    if base is None or speed is None:
        return None  # 该模式禁行此类别
    # 主项：预计通行时间（分钟）。第一目标从"最短加权距离"改为"最省时"——
    # 不在偏好/档位里比较里程，而是比较真实骑行时间。
    t_min = edge.distance_m / 1000.0 / speed * 60.0
    w = t_min * base * _PROFILE_CAT_MULT.get(mode, {}).get(profile, {}).get(edge.category, 1.0)
    if pois and mode == "driving" and profile == "scenic":
        a = graph.nodes[frm]
        b = graph.nodes[edge.target]
        mid = ((a[0] + b[0]) / 2.0, (a[1] + b[1]) / 2.0)
        for pl, pn in pois:
            if haversine_km(mid[0], mid[1], pl, pn) <= _POI_RADIUS_KM:
                w *= _POI_BONUS
                break
    # 备选路线的 avoid 惩罚已移到 _a_star（收缩后一条边覆盖多段原边，需按原边粒度判断）。
    return w


def _mode_components(graph: RoutingGraph, mode: str) -> tuple[dict[int, int], dict[int, int]]:
    """并查集计算该 mode 下的连通分量：返回 (nid→root, root→size)。

    按该 mode 可走边（_BASE_WEIGHT[mode][cat] 非 None）连边。走廊图 ~80万边
    时 ~0.4s，比一次 A* 还便宜，且一次 plan_route 内 snap 起点/终点/途经
    共享一份结果。
    """
    parent: dict[int, int] = {}

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for nid in graph.nodes:
        parent[nid] = nid
    for nid, es in graph.adj.items():
        for e in es:
            if _BASE_WEIGHT.get(mode, {}).get(e.category) is None:
                continue
            if e.target in parent:
                ra, rb = find(nid), find(e.target)
                if ra != rb:
                    parent[ra] = rb
    size: dict[int, int] = {}
    for nid in parent:
        r = find(nid)
        size[r] = size.get(r, 0) + 1
    return parent, size


def _snap_components(graph: RoutingGraph, mode: str) -> tuple[dict[int, int], dict[int, int]]:
    """分量缓存（挂在 graph 上，按 mode 复用，一次 plan_route 内不重算）。"""
    cache = getattr(graph, "_comp_cache", None)
    if cache is None:
        cache = {}
        graph._comp_cache = cache  # type: ignore[attr-defined]
    if mode not in cache:
        parent, size = _mode_components(graph, mode)
        cache[mode] = (parent, size)
    return cache[mode]


def _root_of(parent: dict[int, int], nid: int) -> int:
    """并查集 find（缓存版：_snap_components 已把所有点路径压缩过一轮）。"""
    r = parent[nid]
    if parent.get(r) != r:
        while parent[r] != r:
            parent[r] = parent[parent[r]]
            r = parent[r]
        parent[nid] = r
    return r


# 吸附用的均匀网格：0.005°≈550m@30°N；向外最多扩 _SNAP_MAX_RING 圈找候选，
# 避免每次吸附都排序全图节点（百万节点 × 每段 × 每请求，原实现是 O(N log N)）。
_SNAP_GRID_DEG = 0.005
_SNAP_MAX_RING = 4


def _snap_grid(graph: RoutingGraph) -> dict[tuple[int, int], list[int]]:
    """按节点坐标建均匀网格索引（懒建+缓存）：格 → 节点下标列表。"""
    grid = getattr(graph, "_snap_grid", None)
    if grid is not None:
        return grid
    grid = {}
    cell = _SNAP_GRID_DEG
    lat_arr, lng_arr = graph._lat, graph._lng
    for i in range(len(lat_arr)):
        grid.setdefault((int(lng_arr[i] // cell), int(lat_arr[i] // cell)), []).append(i)
    graph._snap_grid = grid  # type: ignore[attr-defined]
    return grid


def _snap_candidates(graph: RoutingGraph, lat: float, lng: float) -> list[tuple[float, int]]:
    """最近的若干节点 ``[(dist_km, nid), ...]``（按距离升序）。

    以查询点为心、逐圈扩格收集候选；够 ``_SNAP_CANDIDATES`` 个即停。远处（图外）
    无格命中时退回全量扫描兜底。返回**全部**候选（供 mode 分量逻辑在全窗口内选）。
    """
    grid = _snap_grid(graph)
    cell = _SNAP_GRID_DEG
    cx, cy = int(lng // cell), int(lat // cell)
    lat_arr, lng_arr, ids = graph._lat, graph._lng, graph._ids
    seen: set[tuple[int, int]] = set()
    cands: list[tuple[float, int]] = []
    r = 0
    while r <= _SNAP_MAX_RING:
        for gx in range(cx - r, cx + r + 1):
            for gy in range(cy - r, cy + r + 1):
                key = (gx, gy)
                if key in seen:
                    continue
                seen.add(key)
                for i in grid.get(key, ()):
                    cands.append((haversine_km(lat, lng, lat_arr[i], lng_arr[i]), ids[i]))
        if len(cands) >= _SNAP_CANDIDATES:
            break
        r += 1
    if not cands:  # 图外/稀疏：退回全量（罕见，保证不退化）
        cands = [
            (haversine_km(lat, lng, lat_arr[i], lng_arr[i]), ids[i])
            for i in range(len(lat_arr))
        ]
    cands.sort(key=lambda x: x[0])
    return cands


def _nearest_node(
    graph: RoutingGraph, lat: float, lng: float, mode: str | None = None
) -> int:
    """吸附到最近路网节点。

    - ``mode=None``（旧行为，向后兼容）：纯几何最近。
    - ``mode`` 给定：在近邻候选窗口（按几何距排序取前 _SNAP_CANDIDATES 个）
      中，优先选所在连通分量最大的节点；同分量大小下取几何最近。若窗口内
      全不可达（mode 没覆盖到的点，如小图边界），退回纯几何最近兜底——
      不比旧行为更差，对小图/稀疏区不引入新的不可达。

    这样避免端点 precision snap 到 footway/步道死节点：OSM 真点常落在景区
    步道末梢（南桥案例：几何最近 29m 处是个 2 节点 footway 死岛，而 30m
    处就有属于主路网 39 万节点分量的承接点）。靠"几何最近 + 有边可达"挡
    不住这种死岛——死岛内部也有 footway 可达边，需用分量大小过滤。
    """
    ranked = _snap_candidates(graph, lat, lng)
    assert ranked  # 图必须有节点
    best = ranked[0][1]  # 兜底：纯几何最近
    if mode is None:
        return best
    parent, size = _snap_components(graph, mode)
    main_comp = max(size.values()) if size else 0  # 全图主分量大小
    best_size = -1
    best_d = math.inf
    for d, nid in ranked[:_SNAP_CANDIDATES]:
        # 该点在 mode 下至少要能走出去（否则 snap 上去 A* 起步即失败）
        reachable = any(
            _BASE_WEIGHT.get(mode, {}).get(e.category) is not None
            for e in graph.adj.get(nid, [])
        )
        if not reachable:
            continue
        comp = size.get(_root_of(parent, nid), 0)
        # 分量大的优先；同分量取距离近的
        if comp > best_size or (comp == best_size and d < best_d):
            best, best_size, best_d = nid, comp, d
            if main_comp and comp >= main_comp:  # 已选到主分量，无需再扫更远候选
                return best
    return best  # 窗口内有可达点就返回分量最大者，否则保留兜底 ranked[0]


# snap 候选窗口大小：足够覆盖断头末端之外的真实接入点（南桥案例主分量最近
# 承接点在 30m 处，远小于 64 候选覆盖的半径），又不致在百万节点图上扫太远。
_SNAP_CANDIDATES = 64


# 度2链收缩：把"路口—形状点…—路口"之间的中间形状点合并成一条边，减少 A* 的节点/状态数
# （走廊包 70% 节点是度=2 的形状点）。链长超过 _CONTRACT_MAX_M 就在该处留"伪路口"，
# 保证收缩后边的几何误差有界（≈半链长），且起点/终点吸附到被合并节点时归位误差与吸附同量级。
_CONTRACT_MAX_M = 300.0


@dataclass(frozen=True, slots=True)
class _CEdge:
    """收缩后的一条边：target(保留节点) + 里程 + 类别 + via(中间原节点，按序)。

    ``slots`` 省掉每实例 __dict__——收缩图可达数十万边，是规划期的内存大头之一。
    """

    target: int
    distance_m: float
    category: str
    via: tuple[int, ...]


class _ContractedGraph:
    """内存收缩图（不改 pack 格式；挂在 RoutingGraph 上缓存）。"""

    def __init__(self, graph: "RoutingGraph"):
        self.adj: dict[int, list[_CEdge]] = {}
        self._g = graph
        # 原节点（**紧凑下标**）→ 所属保留节点下标；未收缩者指向自身。
        # 用 array 而非 dict：百万级节点下 dict 的 key/value int 对象要 ~70MB，array 只要 4B/项。
        self.node_rep = array("i", range(len(graph._ids)))
        self.coords = graph.nodes
        self._build(graph)

    def rep(self, n: int) -> int:
        i = self._g._id2idx.get(n)
        return n if i is None else self._g._ids[self.node_rep[i]]

    def _build(self, graph: "RoutingGraph") -> None:
        """在 **CSR 下标空间**里收缩（`kept`/`used` 用字节位图，避免百万级 set/tuple 的峰值）。

        仅在产出边上把下标还原成 OSM id（`_CEdge`/`via` 仍存 id，供路径拼接）。
        """
        graph.finalize()  # 构建期图可能还没压成 CSR（测试/ob外路径）
        off, tgt, dist_arr, cats = graph._off, graph._tgt, graph._dist, graph._cat
        ids, idx = graph._ids, graph._id2idx
        n_nodes, n_edges = len(ids), len(tgt)

        # 保留节点：度 != 2，或度=2 但两侧类别不同（类别分界，收缩后单边须同类）
        kept = bytearray(n_nodes)
        for i in range(n_nodes):
            s = off[i]
            if (off[i + 1] - s) != 2 or cats[s] != cats[s + 1]:
                kept[i] = 1
        # 每个弱连通分量至少一个保留节点（纯环/纯链图：任取下标最小的）
        for comp in _weak_components_idx(graph):
            if not any(kept[i] for i in comp):
                kept[min(comp)] = 1

        used = bytearray(n_edges)  # 已用的**原边**位图（按 CSR flat 下标）

        def other_idx(cur_i: int, prev_i: int) -> int:
            """cur_i 唯一的不回到 prev_i 的出边 flat 下标；0 或 >1 条 → -1。"""
            found = -1
            for k in range(off[cur_i], off[cur_i + 1]):
                if tgt[k] != prev_i:
                    if found >= 0:
                        return -1
                    found = k
            return found

        pending = [i for i in range(n_nodes) if kept[i]]  # 新提升的伪路口也继续作为锚点
        while pending:
            a_i = pending.pop()
            for k0 in range(off[a_i], off[a_i + 1]):
                if used[k0]:
                    continue
                used[k0] = 1
                cur_i, prev_i = tgt[k0], a_i
                cat, dist = cats[k0], dist_arr[k0]
                via: list[int] = []
                guard = 0
                while not kept[cur_i] and guard < 1_000_000:
                    guard += 1
                    nk = other_idx(cur_i, prev_i)
                    if nk < 0 or cats[nk] != cat:
                        break  # 异常/类别变化 → 在 cur 处截断
                    if dist + dist_arr[nk] > _CONTRACT_MAX_M:
                        break  # 超过链长上限 → cur 作为伪路口保留
                    via.append(cur_i)
                    used[nk] = 1
                    dist += dist_arr[nk]
                    prev_i, cur_i = cur_i, tgt[nk]
                if not kept[cur_i]:
                    kept[cur_i] = 1  # 截断点提升为保留节点（伪路口/分界）
                    pending.append(cur_i)
                a_id = ids[a_i]
                self.adj.setdefault(a_id, []).append(
                    _CEdge(ids[cur_i], dist, _CODE_CAT[cat], tuple(ids[v] for v in via))
                )
                for v in via:
                    if self.node_rep[v] == v:  # 等价 dict.setdefault（首次写入才生效）
                        self.node_rep[v] = a_i


def _contraction(graph: "RoutingGraph") -> _ContractedGraph:
    c = getattr(graph, "_contracted", None)
    if c is None:
        c = _ContractedGraph(graph)
        graph._contracted = c  # type: ignore[attr-defined]
    return c


def _weak_components_idx(graph: "RoutingGraph") -> "Iterator[list[int]]":
    """连通分量（**紧凑下标**，惰性生成器：一次只持一个分量，`seen` 用字节位图）。

    只沿出边走（与原实现一致）；缩调用它保证每个分量至少一个保留节点。
    """
    off, tgt = graph._off, graph._tgt
    n_nodes = len(graph._ids)
    seen = bytearray(n_nodes)
    for start in range(n_nodes):
        if seen[start]:
            continue
        seen[start] = 1
        comp = [start]
        stack = [start]
        while stack:
            i = stack.pop()
            for k in range(off[i], off[i + 1]):
                j = tgt[k]
                if not seen[j]:
                    seen[j] = 1
                    comp.append(j)
                    stack.append(j)
        yield comp


def _walk_chain(graph: "RoutingGraph", a: int, b: int, max_hops: int = 100000) -> list[int]:
    """原图上沿链从 a 走到 b 的节点序列（含端点）。用于收缩图端点归位的精确拼接。"""
    if a == b:
        return [a]
    tb = graph.nodes.get(b)
    path = [a]
    prev, cur = -1, a
    for _ in range(max_hops):
        nxts = [e.target for e in graph.adj.get(cur, []) if e.target != prev]
        if not nxts:
            break
        nxt = min(nxts, key=lambda t: haversine_km(*graph.nodes[t], *tb) if tb else 0.0)
        prev, cur = cur, nxt
        path.append(cur)
        if cur == b:
            return path
    return [a, b]


def _bearing_deg(a: tuple[float, float], b: tuple[float, float]) -> float:
    """a→b 方位角（度，正北 0、顺时针；a/b 为 (lat, lng)）。经度差按纬度收缩。"""
    dlat = b[0] - a[0]
    dlng = (b[1] - a[1]) * math.cos(math.radians((a[0] + b[0]) / 2.0))
    return math.degrees(math.atan2(dlng, dlat))


def _turn_penalty(
    prev: tuple[float, float] | None, cur: tuple[float, float], nxt: tuple[float, float]
) -> float:
    """在 cur 处由 prev→cur 转到 cur→nxt 的转向代价（分钟等價）。起点(prev=None)→0。"""
    if prev is None:
        return 0.0
    ang = abs(((_bearing_deg(cur, nxt) - _bearing_deg(prev, cur) + 540.0) % 360.0) - 180.0)
    if ang < _TURN_MIN_ANGLE_DEG:
        return 0.0
    return _TURN_FLAT_MIN + _TURN_ANGLE_MIN * (ang / 180.0) ** 2


def _switch_penalty(prev_cat: str | None, cat: str) -> float:
    """道路类别切换代价（分钟等價）；安静路↔机动车道 额外加罚（保连续骑行道）。"""
    if prev_cat is None or prev_cat == cat:
        return 0.0
    p = _SWITCH_FLAT_MIN
    if (prev_cat in _QUIET_CATS) != (cat in _QUIET_CATS):
        p += _SWITCH_QUIET_EXTRA_MIN
    return p


def _a_star(
    graph: RoutingGraph,
    start: int,
    target: int,
    mode: str,
    profile: str,
    pois: list[tuple[float, float]] | None,
    avoid_edges: set[tuple[int, int]] | None = None,
    max_expansions: int = _MAX_ASTAR_EXPANSIONS,
) -> list[int] | None:
    """A*（时间制代价）。**状态 = (节点, 来向节点)**——转角与类别切换惩罚需知道从哪来。

    - 启发式：按该模式"最快可能有效速度"折算的时间下界（≤ 任何真实代价 → 可采纳）。
    - 边代价 = 时间(分钟) × 偏好 × 档位（见 _edge_cost）。
    - 节点代价 = 转角惩罚 + 类别切换惩罚（见上）。
    """
    if start == target:
        return [start]

    # 在**度2链收缩图**上搜索（节点/状态数大幅减少）；输出时展开还原为原节点路径，
    # 调用方（plan_route / _route_pair）看到的仍是原图节点路径，无需改动。
    cont = _contraction(graph)
    s = cont.rep(start)
    t = cont.rep(target)
    if s == t:
        return _walk_chain(graph, start, target)
    cadj = cont.adj

    heur_speed = _heur_speed_for(mode, profile)
    # 景点折扣会让真实边代价低于"按速度算的下界"→ 若不计入，h 就不可采纳（A* 会找错路）。
    if pois and mode == "driving" and profile == "scenic":
        heur_speed = heur_speed / _POI_BONUS
    heur_min_per_km = 60.0 / heur_speed
    # 备选轮（带 avoid 惩罚）用加权 A*：放大启发式换取大幅加速、放弃最优性（备选本就近似）。
    w_heur = _ALT_HEUR_INFLATE if avoid_edges else _HEUR_INFLATE
    # 性格权重：决定"顺直优先"还是"骑行道连续优先"（见 _ALT_PROFILES）
    turn_w = _PROFILE_TURN.get(profile, 1.0)
    switch_w = _PROFILE_SWITCH.get(profile, 1.0)

    def h(n: int) -> float:
        nlat, nlng = graph.nodes[n]
        tlat, tlng = graph.nodes[t]
        return haversine_km(nlat, nlng, tlat, tlng) * heur_min_per_km

    START_PREV = -1  # 起点无来向
    g_cost: dict[tuple[int, int], float] = {(s, START_PREV): 0.0}
    came: dict[tuple[int, int], tuple[int, int]] = {}
    came_edge: dict[tuple[int, int], _CEdge] = {}
    pq: list[tuple[float, float, int, int, str | None]] = [
        (w_heur * h(s), 0.0, s, START_PREV, None)
    ]
    visited: set[tuple[int, int]] = set()
    expansions = 0
    while pq:
        _f, g, n, prev, prev_cat = heapq.heappop(pq)
        state = (n, prev)
        if state in visited:
            continue
        visited.add(state)
        expansions += 1
        if max_expansions and expansions > max_expansions:
            raise AStarBudgetExceeded("路线规划超出计算预算（路线过长/路网过密），请缩短或拆分")
        if n == t:
            # 回溯收缩路径的边 → 展开成原节点序列
            edges: list[_CEdge] = []
            cur = state
            while cur in came:
                edges.append(came_edge[cur])
                cur = came[cur]
            edges.reverse()
            c_nodes = [s]
            for e in edges:
                c_nodes.extend(e.via)
                c_nodes.append(e.target)
            pre = _walk_chain(graph, start, s) if start != s else [start]
            post = _walk_chain(graph, t, target) if target != t else [target]
            return pre + c_nodes[1:] + post[1:]
        prev_coord = graph.nodes[prev] if prev != START_PREV else None
        cur_coord = graph.nodes[n]
        for e in cadj.get(n, []):
            cost = _edge_cost(graph, n, e, mode, profile, pois)
            if cost is None:
                continue
            # avoid：收缩边覆盖多段原边 → 逐原边对判断（任一段命中即惩罚）
            if avoid_edges:
                seq = (n, *e.via, e.target)
                if any((seq[i], seq[i + 1]) in avoid_edges for i in range(len(seq) - 1)):
                    cost *= _AVOID_FACTOR
            ng = (
                g
                + cost
                + turn_w * _turn_penalty(prev_coord, cur_coord, graph.nodes[e.target])
                + switch_w * _switch_penalty(prev_cat, e.category)
            )
            key = (e.target, n)
            if key not in g_cost or ng < g_cost[key] - 1e-9:
                g_cost[key] = ng
                came[key] = state
                came_edge[key] = e
                heapq.heappush(pq, (ng + w_heur * h(e.target), ng, e.target, n, e.category))
    return None


def _point_seg_dist2(
    p: tuple[float, float], a: tuple[float, float], b: tuple[float, float]
) -> float:
    """点到线段距离（经纬近似平方，够找最近路即可）。"""
    px, py = p; ax, ay = a; bx, by = b
    abx, aby = bx - ax, by - ay
    denom = abx * abx + aby * aby
    if denom <= 1e-12:
        dx, dy = px - ax, py - ay
        return dx * dx + dy * dy
    t = ((px - ax) * abx + (py - ay) * aby) / denom
    t = max(0.0, min(1.0, t))
    qx, qy = ax + t * abx, ay + t * aby
    dx, dy = px - qx, py - qy
    return dx * dx + dy * dy


def nearest_edge(
    graph: RoutingGraph, lat: float, lng: float, mode: str | None = None
) -> dict[str, Any] | None:
    """找点击坐标最近的路网边（即"这条道路"）。

    返回 {u: [lng,lat], v: [lng,lat], category, distance} —— u/v 为该道路两端的
    路网节点坐标。mode 给定时优先可走该类边（禁行边跳过，让选路贴合可骑行/步行道）。

    Returns: dict | None（图无任何可走边时）
    """
    p = (lat, lng)
    best: dict[str, Any] | None = None
    bd = math.inf
    for frm, es in graph.adj.items():
        a = graph.nodes[frm]
        for e in es:
            if mode is not None and _BASE_WEIGHT.get(mode, {}).get(e.category) is None:
                continue
            b = graph.nodes[e.target]
            d = _point_seg_dist2(p, a, b)
            if d < bd:
                bd = d
                best = {
                    "u": [a[1], a[0]],
                    "v": [b[1], b[0]],
                    "category": e.category,
                    "distance": round(math.sqrt(d) * _KM_PER_DEG * 1000.0, 0),
                }
    return best


def _edges_between(graph: RoutingGraph, frm: int, target: int) -> RouteEdge | None:
    for e in graph.adj.get(frm, []):
        if e.target == target:
            return e
    return None


def _path_edges(graph: RoutingGraph, path: list[int]) -> set[tuple[int, int]]:
    """把 A* 节点路径转成有向边集合（备选路线的 avoid 集）。

    无向路在图里以 A→B、B→A 两条有向边建模，这里对每个连续节点对**双向标记**，
    否则下一轮同一条路反方向仍按原价可用。
    """
    edges: set[tuple[int, int]] = set()
    for a, b in zip(path, path[1:]):
        if _edges_between(graph, a, b) is not None:
            edges.add((a, b))
            edges.add((b, a))
    return edges


# ---------- 二进制转储（子进程建图 → 父进程读回；数组直读，父进程内存 = 数组本身） ----------

_BIN_MAGIC = b"TFG1"
# 格式版本：**加/删并列数组或改写出顺序就要 +1**。该产物只活在临时目录、只做同机
# 父子进程传递，不做向后兼容——但旧文件若被误喂进来，meta 里的版本号能让 load 明确报错，
# 而不是按错位的字节读出张乱图。
_BIN_VERSION = 2


def dump_graph_binary(graph: RoutingGraph, path: Path) -> Path:
    """把图写成二进制（header + 各并列数组原样 tofile）。仅供同机子进程/父进程传递。"""
    graph.finalize()
    path.parent.mkdir(parents=True, exist_ok=True)
    meta = {
        "v": _BIN_VERSION,
        "n": len(graph._ids),
        "e": len(graph._tgt),
        "nn": len(graph._names),
    }
    head = json.dumps(meta).encode("utf-8")
    with open(path, "wb") as f:
        f.write(_BIN_MAGIC)
        f.write(struct.pack("<I", len(head)))
        f.write(head)
        for arr in (graph._ids, graph._lat, graph._lng, graph._off,
                    graph._tgt, graph._dist, graph._cat, graph._surf, graph._safe,
                    graph._name_idx):
            arr.tofile(f)
        # 去重名字表（几千条短串）→ 一段 JSON 收尾，不值得为它设计更紧凑的编码。
        f.write(json.dumps(graph._names, ensure_ascii=False).encode("utf-8"))
    return path


def load_graph_binary(path: Path) -> RoutingGraph:
    """从 :func:`dump_graph_binary` 产物还原图（数组 fromfile，不经 JSON 中间结构）。"""
    g = RoutingGraph()
    with open(path, "rb") as f:
        if f.read(4) != _BIN_MAGIC:
            raise ValueError(f"不是图二进制文件: {path}")
        (hlen,) = struct.unpack("<I", f.read(4))
        meta = json.loads(f.read(hlen))
        if int(meta.get("v", 0)) != _BIN_VERSION:
            raise ValueError(
                f"图二进制版本不符（文件 {meta.get('v')}，期望 {_BIN_VERSION}）: {path}"
            )
        n, e = int(meta["n"]), int(meta["e"])

        def rd(typecode: str, count: int):
            a = array(typecode)
            a.fromfile(f, count)
            return a

        g._ids = rd("q", n)
        g._lat = rd("d", n)
        g._lng = rd("d", n)
        g._off = rd("i", n + 1)
        g._tgt = rd("i", e)
        g._dist = rd("f", e)
        g._cat = rd("b", e)
        g._surf = rd("b", e)
        g._safe = rd("b", e)
        g._name_idx = rd("i", e)
        g._names = list(json.loads(f.read().decode("utf-8")))
    g._name2idx = {nm: i for i, nm in enumerate(g._names)}
    g._id2idx = {int(nid): i for i, nid in enumerate(g._ids)}
    g._buckets = None
    return g


def plan_route(
    graph: RoutingGraph,
    points: list[dict[str, Any]],
    mode: str = "driving",
    profile: str = "balanced",
    pois: list[tuple[float, float]] | None = None,
    avoid_edges: set[tuple[int, int]] | None = None,
) -> dict[str, Any] | None:
    """按 始终/途经点 生成一条折线（GeoJSON LineString，[lng, lat]）。

    - 只取有坐标的点（无坐标点仅作标注，跳过）。
    - 相邻定位点之间 A* 最短路，按 mode×profile 边权；任一段不可达 → None。
    - ``avoid_edges``：对「上一轮已用过的有向边」施加权重惩罚（备选路线用），默认 None。
    - 返回 {"line": …, "distance_km": …}，里程为路网真值。
    """
    located = [p for p in points if p.get("lat") is not None and p.get("lng") is not None]
    if len(located) < 2:
        return None
    coords: list[list[float]] = []
    total_m = 0.0
    for i in range(len(located) - 1):
        frm = _nearest_node(graph, located[i]["lat"], located[i]["lng"], mode)
        target = _nearest_node(graph, located[i + 1]["lat"], located[i + 1]["lng"], mode)
        path = _a_star(graph, frm, target, mode, profile, pois, avoid_edges)
        if path is None:
            return None
        seg_distance = 0.0
        for j in range(len(path) - 1):
            e = _edges_between(graph, path[j], path[j + 1])
            assert e is not None
            seg_distance += e.distance_m
        total_m += seg_distance
        seg_coords = [[graph.nodes[n][1], graph.nodes[n][0]] for n in path]
        if coords and coords[-1] == seg_coords[0]:
            coords.extend(seg_coords[1:])
        else:
            coords.extend(seg_coords)
    return {
        "line": {"type": "LineString", "coordinates": coords},
        "distance_km": round(total_m / 1000.0, 1),
        "time_min": route_time_min(graph, coords, mode),
    }


def plan_loop_candidates(
    graph: RoutingGraph,
    lat: float,
    lng: float,
    mode: str = "driving",
    min_perimeter_km: float = 10.0,
    max_perimeter_km: float = 160.0,
    max_candidates: int = 4,
    node_budget: int = 250000,
) -> list[dict[str, Any]]:
    """从锚点生成"经过该点"的闭合环候选（小/中/大），无预处理、不落库。

    思路（环线 = 经过锚点 S 的环）：
    - 以 S 的每个可走邻居为源做**多源 Dijkstra**（各源初值 = 边 S→邻 的距离）；
    - 某节点被"两个不同源"到达 → 两条路径 + S 拼成一条闭环，周长 = 两源累计距离之和；
    - 按周长分层收割（≥min ≤max），去重后取至多 max_candidates 条（低→高 = 小→大环）。
    - 无环（邻居 <2 / 分量内无可达汇合）→ 返回 []。
    依赖：mode 可走类别（_BASE_WEIGHT[mode][cat] 非 None）、graph.adj 有向边。
    """
    s = _nearest_node(graph, lat, lng, mode)
    if s is None:
        return []
    allowed = {
        cat for cat, base in _BASE_WEIGHT.get(mode, {}).items()
        if isinstance(base, (int, float))
    }
    roots = [(e.target, e.distance_m) for e in graph.adj.get(s, []) if e.category in allowed]
    if len(roots) < 2:
        return []
    # 每节点维护至多 2 个"来自不同源"的状态 (dist, root_idx, prev)
    best: dict[int, list[tuple[float, int, int]]] = {}

    def set_state(n: int, ri: int, prev: int, nd: float) -> bool:
        arr = best.setdefault(n, [])
        for k, (d0, r0, _p) in enumerate(arr):
            if r0 == ri:
                if d0 <= nd:
                    return False
                arr.pop(k)
                break
        arr.append((nd, ri, prev))
        arr.sort(key=lambda x: x[0])
        if len(arr) > 2:
            arr.pop()  # 同一节点只留 2 个最好且不同源的状态
        return True

    heap: list[tuple[float, int, int]] = []
    for ri, (nbr, c0) in enumerate(roots):
        if nbr == s or nbr not in graph.nodes:
            continue
        set_state(nbr, ri, s, c0)
        heapq.heappush(heap, (c0, ri, nbr))

    MIN_M = min_perimeter_km * 1000.0
    MAX_M = max_perimeter_km * 1000.0
    rings: list[tuple[float, int, int, int]] = []  # (perim_m, meet_node, ri, rj)
    explored = 0
    while heap and explored < node_budget:
        cost, ri, n = heapq.heappop(heap)
        arr = best.get(n, [])
        cur = next((x for x in arr if x[1] == ri), None)
        if cur is None or cur[0] < cost - 1e-9:
            continue  # 该状态已被覆盖
        explored += 1
        other = next((x for x in arr if x[1] != ri), None)
        if other is not None:
            perim = cost + other[0]
            if MIN_M <= perim <= MAX_M:
                rings.append((perim, n, ri, other[1]))
            continue  # 已成环，从 n 不再扩展，避免越绕越乱
        for e in graph.adj.get(n, []):
            if e.category not in allowed or e.target == s:
                continue  # 不重新经过锚点
            nd = cost + e.distance_m
            t = e.target
            has_from_ri = any(r0 == ri and d0 <= nd for d0, r0, _ in best.get(t, []))
            if has_from_ri:
                continue
            if set_state(t, ri, n, nd):
                heapq.heappush(heap, (nd, ri, t))

    def path_back(n: int, ri: int) -> list[int]:
        """自 n 沿该源状态回追到锚点 s（不含 s，含 n）。"""
        out: list[int] = []
        cur = n
        while cur != s:
            out.append(cur)
            arr = best[cur]
            st = next(x for x in arr if x[1] == ri)
            cur = st[2]
        return out  # [n, ..., nbr]

    out: list[dict[str, Any]] = []
    seen_perim: set[int] = set()
    for perim, n, ri, rj in sorted(rings):
        pkm = round(perim / 1000.0)
        if pkm in seen_perim:
            continue  # 同一公里级的近重复环丢弃
        seen_perim.add(pkm)
        pa = path_back(n, ri)  # [n, ..., nbrA]
        pb = path_back(n, rj)  # [n, ..., nbrB]
        nodes_ring = [s] + list(reversed(pa)) + pb[1:] + [s]  # S→A路径→(n)→B路径→S
        coords = [[graph.nodes[x][1], graph.nodes[x][0]] for x in nodes_ring]
        out.append(
            {
                "line": {"type": "LineString", "coordinates": coords},
                "distance_km": round(perim / 1000.0, 1),
                "time_min": route_time_min(graph, coords, mode),
            }
        )
        if len(out) >= max_candidates:
            break
    return out


# ---------- 环绕中心环（绕景区 / 环湖）：射线 / 门(gate)法 ----------
#
# 与 plan_loop_candidates（环必须"经过锚点"）互补：这里给定一个**要被环包围的中心点**
# （景区/湖心，可无路网），找**包围它的最小路网闭环**。做法：从中心向东引射线，跨射线的
# 边即「门」；闭合环跨射线奇数次 ⟺ 包围中心（射线法判据）。取每道门的最短路补成环、复核
# 包围后按周长排序。无需水域 polygon（DESIGN §204 的 C 档沿湖岸路由是另一码事）。
# 起点切到环上离锚点最近的节点（锚点仍是出发/回到点）。


def _subgraph_within(
    graph: RoutingGraph,
    start: int,
    allowed: set[str],
    radius_m: float,
    node_budget: int,
) -> tuple[dict[int, tuple[float, float]], dict[int, list[tuple[int, float, str]]], set[int]]:
    """从 start 出发、按可走类别做**距离受限 Dijkstra**，取 radius_m 内子图。

    返回 (nodes, adj, boundary)：adj 只保留**两端都在子图内**的有向边 (target, distance_m,
    category)（面遍历要求无悬空边）；boundary 是"贴着半径切边"的节点集合——面遍历在这些
    节点处会切出**伪面**（子图外边界），调用方据此丢弃含 boundary 节点的面。
    """
    dist: dict[int, float] = {start: 0.0}
    heap: list[tuple[float, int]] = [(0.0, start)]
    while heap and len(dist) < node_budget:
        d, n = heapq.heappop(heap)
        if d > dist.get(n, math.inf) + 1e-9:
            continue
        for e in graph.adj.get(n, []):
            if e.category not in allowed:
                continue
            nd = d + e.distance_m
            if nd > radius_m:
                continue
            if nd < dist.get(e.target, math.inf) - 1e-9:
                dist[e.target] = nd
                heapq.heappush(heap, (nd, e.target))
    nodes = {nid: graph.nodes[nid] for nid in dist if nid in graph.nodes}
    adj: dict[int, list[tuple[int, float, str]]] = {}
    boundary: set[int] = set()
    for nid in nodes:
        lst: list[tuple[int, float, str]] = []
        for e in graph.adj.get(nid, []):
            if e.category not in allowed:
                continue
            if e.target in nodes:
                lst.append((e.target, e.distance_m, e.category))
            else:
                boundary.add(nid)  # 有边出子图 → 该节点处是切边
        adj[nid] = lst
    return nodes, adj, boundary


def _point_in_ring(pts: list[tuple[float, float]], lat: float, lng: float) -> bool:
    """射线法：点 (lat,lng) 是否在多边形 pts（(lat,lng) 序）内。"""
    inside = False
    n = len(pts)
    j = n - 1
    for i in range(n):
        yi, xi = pts[i]
        yj, xj = pts[j]
        if (yi > lat) != (yj > lat):
            if lng < (xj - xi) * (lat - yi) / (yj - yi) + xi:
                inside = not inside
        j = i
    return inside


def _rotate_ring_to(ring: list[int], nodes: dict[int, tuple[float, float]], lat: float, lng: float) -> list[int]:
    """把环旋转到"离 (lat,lng) 最近的环节点"为首（出发/回到点）。"""
    best_i, best_d = 0, math.inf
    for i, nid in enumerate(ring):
        nlat, nlng = nodes[nid]
        d = haversine_km(lat, lng, nlat, nlng)
        if d < best_d:
            best_d, best_i = d, i
    return ring[best_i:] + ring[:best_i]


def plan_enclosing_loop(
    graph: RoutingGraph,
    center_lat: float,
    center_lng: float,
    mode: str = "driving",
    anchor_lat: float | None = None,
    anchor_lng: float | None = None,
    min_perimeter_km: float = 10.0,
    max_perimeter_km: float = 160.0,
    max_candidates: int = 4,
    radius_m: float = 40000.0,
    node_budget: int = 200000,
) -> list[dict[str, Any]]:
    """包围 center 的最小路网闭环（绕景区/环湖）——射线/门(gate)法。

    center 可无路网（湖心）——不吸附，用**原始坐标**当"要被包围的点"。从 center 向东
    引一条射线：凡跨该射线的可走边都是一道「门」。闭合环跨射线**奇数次** ⟺ 包围 center
    （射线法判据，对自交/非平面闭环仍成立）。对每道门取"不重走该门的最短路"补成环 =
    跨射线一次的极小环；再复核确实包围 center；按周长小→大、整数 km 去重，取至多
    `max_candidates` 条。起点切到环上离 anchor 最近的节点（未给 anchor 则离 center 最近）。

    比早前的"平面面遍历"稳：真实 OSM 非平面（立交交叉不打结点、护栏断链）切不出面，
    骑行/徒步常返回 0；射线法只依赖"点在闭环内外"，不受非平面影响。
    """
    allowed = {
        cat for cat, base in _BASE_WEIGHT.get(mode, {}).items()
        if isinstance(base, (int, float))
    }
    if not allowed or not graph.nodes:
        return []
    start = _nearest_node(graph, center_lat, center_lng, mode)
    nodes, adj, _boundary = _subgraph_within(graph, start, allowed, radius_m, node_budget)
    if start not in nodes:
        return []
    # 收集跨"向东射线"(lat==center_lat, lng>center_lng)的可走边 → 门（北端+南端+门长+交点经度）。
    gates: list[tuple[float, int, int, float]] = []
    for u, lst in adj.items():
        yu, xu = nodes[u]
        for v, w, _c in lst:
            yv, xv = nodes[v]
            if (yu > center_lat) == (yv > center_lat):
                continue  # 同侧（含与射线共线）不跨射线
            xc = xu + (xv - xu) * (center_lat - yu) / (yv - yu)  # 交点经度（yv≠yu）
            if xc <= center_lng:
                continue  # 交点在射线反向（西侧）
            north, south = (u, v) if yu > yv else (v, u)
            gates.append((xc, north, south, w))
    if not gates:
        return []
    # 近门优先（小环先出）；门过多时只取最近一批控算量；同 (north,south) 去重。
    gates.sort(key=lambda g: g[0])
    uniq: list[tuple[float, int, int, float]] = []
    seen_gate: set[tuple[int, int]] = set()
    for g in gates:
        if (g[1], g[2]) in seen_gate:
            continue
        seen_gate.add((g[1], g[2]))
        uniq.append(g)
        if len(uniq) >= 60:
            break
    MIN_M = min_perimeter_km * 1000.0
    MAX_M = max_perimeter_km * 1000.0
    found: list[tuple[float, list[int]]] = []  # (周长m, 环节点序 north…south，闭合边=门)
    for _xc, north, south, w in uniq:
        # north→south 且**跨射线偶数次**的最短路 = 从西侧绕回（不跨门）。补上门边（跨射线
        # 一次）→ 整环跨射线奇数次 ⟺ 包围 center。普通最短路会走东侧直角回路（未包围）。
        got = _shortest_even_path(adj, nodes, north, south, center_lat, center_lng)
        if got is None:
            continue
        path, plen = got  # north … south
        pts = [nodes[n] for n in path]
        if len(pts) < 3 or not _point_in_ring(pts, center_lat, center_lng):
            continue  # 复核仍不包围（病态）→ 丢弃
        perim = plen + w  # 路径 + 闭合的门边
        if MIN_M <= perim <= MAX_M:
            found.append((perim, path))
    if not found:
        return []
    found.sort(key=lambda x: x[0])
    out: list[dict[str, Any]] = []
    seen: set[int] = set()
    for perim, ring in found:
        pkm = round(perim / 1000.0)
        if pkm in seen:
            continue  # 同一公里级近重复环丢弃
        seen.add(pkm)
        if anchor_lat is not None and anchor_lng is not None:
            rlat, rlng = anchor_lat, anchor_lng
        else:
            rlat, rlng = center_lat, center_lng
        ring2 = _rotate_ring_to(ring, nodes, rlat, rlng)
        coords = [[nodes[nid][1], nodes[nid][0]] for nid in ring2]
        coords.append(list(coords[0]))  # 闭合
        out.append(
            {
                "line": {"type": "LineString", "coordinates": coords},
                "distance_km": round(perim / 1000.0, 1),
                "time_min": route_time_min(graph, coords, mode),
            }
        )
        if len(out) >= max_candidates:
            break
    return out


def _crosses_east_ray(a: tuple[float, float], b: tuple[float, float], clat: float, clng: float) -> bool:
    """线段 a→b 是否跨"从 (clat,clng) 向东"的射线（纬度线 lat=clat、经度>clng）。"""
    ya, xa = a
    yb, xb = b
    if (ya > clat) == (yb > clat):
        return False
    xc = xa + (xb - xa) * (clat - ya) / (yb - ya)
    return xc > clng


def _shortest_even_path(
    adj: dict[int, list[tuple[int, float, str]]],
    nodes: dict[int, tuple[float, float]],
    src: int,
    dst: int,
    clat: float,
    clng: float,
) -> tuple[list[int], float] | None:
    """子图内 src→dst 且**跨射线偶数次**的最短路（双覆盖 (node,parity) Dijkstra）。

    用于"门"环：src/dst 分居射线两侧，跨射线偶数次 ⟺ 绕射线**原点西侧**回到 dst（不直穿
    东侧近路）——正是"绕中心一圈"的那半段。返回 (路径节点序 src…dst, 距离m)；不可达 → None。
    """
    if src == dst:
        return None
    start = (src, 0)
    goal = (dst, 0)
    dist: dict[tuple[int, int], float] = {start: 0.0}
    prev: dict[tuple[int, int], tuple[int, int]] = {}
    heap: list[tuple[float, int, int]] = [(0.0, src, 0)]
    while heap:
        d, n, p = heapq.heappop(heap)
        if d > dist.get((n, p), math.inf) + 1e-9:
            continue
        if (n, p) == goal:
            break
        na = nodes[n]
        for t, w, _c in adj.get(n, ()):
            p2 = p ^ (1 if _crosses_east_ray(na, nodes[t], clat, clng) else 0)
            st = (t, p2)
            nd = d + w
            if nd < dist.get(st, math.inf) - 1e-9:
                dist[st] = nd
                prev[st] = (n, p)
                heapq.heappush(heap, (nd, t, p2))
    if goal not in dist:
        return None
    path = [dst]
    st = goal
    while st != start:
        st = prev[st]
        path.append(st[0])
    path.reverse()
    return path, dist[goal]