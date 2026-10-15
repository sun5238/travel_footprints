"""PBF→区域路网包构建工具（M4 路书 Pi，ADR-0008）。

构建时可选在线：用户先自取 OSM PBF extract（Geofabrik / BBBike，免费无账号），
再在本地用本工具构建成区域路网包（JSON）。pyrosm 是**构建时**依赖，本模块惰性
导入——不装 pyrosm 时运行时完全不受影响（store 惰性加载包）。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .routing import RouteEdge, RoutingGraph, haversine_km, save_pack

# OSM highway 标签 → 路由类别（与 routing._BASE_WEIGHT 对齐）。
# 取值清单以 OSM Carto 线型图例为准（https://wiki.openstreetmap.org/wiki/OpenStreetMap_Carto/Lines）
# ——凡图例里出现的 highway 值都必须在此「有条目」：要么映射到某类别，要么进 _KNOWN_EXCLUDED
# 显式排除。设计上禁止"漏掉即静默丢弃"：test_packbuild 有覆盖性测试守住这一点。
_HIGHWAY_TO_CATEGORY: dict[str, str] = {
    # 机动车干道（importance scale）
    "motorway": "motorway", "motorway_link": "motorway",
    "trunk": "trunk", "trunk_link": "trunk",
    "primary": "primary", "primary_link": "primary",
    "secondary": "secondary", "secondary_link": "secondary",
    "tertiary": "tertiary", "tertiary_link": "tertiary",
    # 生活性/未知等级道路
    "unclassified": "residential", "residential": "residential",
    "living_street": "residential", "road": "residential",
    "service": "service", "services": "service",
    # 非机动车 / 慢行
    "cycleway": "cycleway",
    "path": "path",
    "track": "track", "track_grade1": "track", "track_grade2": "track",
    "track_grade3": "track", "track_grade4": "track", "track_grade5": "track",
    "bridleway": "path",
    # 步行（步道/台阶/廊道/站台）
    "footway": "footway", "pedestrian": "footway",
    "steps": "footway", "corridor": "footway", "platform": "footway",
}

# 图例里出现、但**不进入路网**的 highway 值（显式登记，避免与"漏配"混淆）：
#   施工中 / 规划中 / 赛车道 / 公交专用导轨 / 逃生道 —— 均不可骑行/步行。
_KNOWN_EXCLUDED: frozenset[str] = frozenset({
    "construction", "proposed", "raceway", "bus_guideway", "busway", "escape",
})

# OSM Carto 线型图例中出现的全部 highway 取值（覆盖性测试的基准）。
_CARTO_LINE_HIGHWAYS: frozenset[str] = frozenset({
    "motorway", "motorway_link", "trunk", "trunk_link",
    "primary", "primary_link", "secondary", "secondary_link",
    "tertiary", "tertiary_link", "unclassified", "residential", "living_street",
    "road", "service", "track", "path", "footway", "cycleway", "bridleway",
    "pedestrian", "steps", "platform", "raceway", "bus_guideway", "construction",
})

_ONE_WAY_FORWARD = {"yes", "true", "1"}
_ONE_WAY_REVERSE = {"-1", "reverse"}


def classify_highway(tag: str | None) -> str | None:
    """OSM highway 标签 → 路由类别（未知/不参与路由返回 None）。"""
    tag = (tag or "").strip()
    return _HIGHWAY_TO_CATEGORY.get(tag)


def _line_distance_m(geometry: Any) -> float | None:
    """取线几何首尾点的大圆距离作边里程（区域尺度够用）。"""
    try:
        coords = list(geometry.coords)
        if len(coords) < 2:
            return None
        (lng1, lat1) = coords[0]
        (lng2, lat2) = coords[-1]
        return round(haversine_km(lat1, lng1, lat2, lng2) * 1000.0, 1)
    except (AttributeError, TypeError, ValueError):
        return None


def pbf_to_graph(pbf_path: Path, bbox: tuple[float, float, float, float] | None = None) -> RoutingGraph:
    """读 OSM PBF → RoutingGraph。pyrosm 未装时给出清晰指引。

    ``bbox=(minlon, minlat, maxlon, maxlat)`` 可限制只取该框内路网（例如从省级
    PBF 里只建成都 area，省得 osmium 先裁剪）。
    """
    try:
        import pyrosm  # type: ignore[import-not-found]  # noqa: F401  (构建时依赖，惰性导入)
    except ImportError as exc:
        raise ValueError(
            "构建路网包需要 pyrosm（构建时依赖）："
            "./scripts/build-routing-pack.sh 会自动安装；"
            "或 pip install --target .pylibs -r backend/requirements-build.txt"
        ) from exc

    osm = pyrosm.OSM(str(pbf_path), bounding_box=list(bbox) if bbox else None)
    # pyrosm 0.13+ 删除了 get_nodes()，get_network 改为需 network_type 参数；
    # get_network("walking", nodes=True) 返回 (node_gdf, edges)，把每条 way 切成
    # 逐段边并附 OSM 原生 node id（u/v 列），node_gdf 带 id/lat/lon —— 这正是
    # 建图所需的真实拓扑（旧无参 get_network 返回 way-level MultiLineString 无 u/v）。
    # network_type="all" 取**全部** ways（含 highway=cycleway 独立骑行道——"walking" 会漏掉
    # 它，导致绿道/骑行道整类缺失，是"规划不走绿道"的根因）；运行时再按 mode 过滤。
    # 与 walking 一样是双向图（pyrosm 对 all 亦 force_bidirectional）。
    nodes_df, net = osm.get_network("all", nodes=True)

    try:
        node_map: dict[int, tuple[float, float]] = {}
        for _, row in nodes_df.iterrows():
            node_map[int(row["id"])] = (float(row["lat"]), float(row["lon"]))
    except (KeyError, TypeError) as exc:
        raise ValueError("PBF 节点表缺少 id/lat/lon 列") from exc

    graph = RoutingGraph()
    for node_id, (lat, lng) in node_map.items():
        graph.add_node(node_id, lat, lng)

    required = {"u", "v", "highway"}
    missing = required - set(net.columns)
    if missing:
        raise ValueError(f"PBF 网络表缺少列: {sorted(missing)}")

    for _, row in net.iterrows():
        category = classify_highway(row.get("highway"))
        if category is None:
            continue
        distance_m = _line_distance_m(row.get("geometry"))
        if distance_m is None:
            continue
        a = int(row["u"])
        b = int(row["v"])
        if a not in graph.nodes or b not in graph.nodes:
            continue
        oneway = row.get("oneway")
        oneway_str = str(oneway).strip().lower() if oneway is not None else ""
        if oneway_str in _ONE_WAY_REVERSE:
            graph.add_edge(b, RouteEdge(a, distance_m, category))
        elif oneway_str in _ONE_WAY_FORWARD:
            graph.add_edge(a, RouteEdge(b, distance_m, category))
        else:
            graph.add_edge(a, RouteEdge(b, distance_m, category))
            graph.add_edge(b, RouteEdge(a, distance_m, category))
    return graph


def main(argv: list[str] | None = None) -> None:
    import argparse

    ap = argparse.ArgumentParser(description="构建区域路网包（OSM PBF → JSON 包）")
    ap.add_argument("--pbf", required=True, help="OSM PBF extract 路径（Geofabrik/BBBike）")
    ap.add_argument(
        "--out",
        default="routing/pack.json",
        help="输出区域路网包路径（默认 routing/pack.json，放数据根下）",
    )
    ap.add_argument(
        "--bbox",
        default=None,
        help="可选 只取该框内路网（minlon,minlat,maxlon,maxlat，逗号分隔）——"
        "如从四川省级 PBF 只建成都，省得 osmium 裁剪",
    )
    args = ap.parse_args(argv)

    bbox = (
        tuple(float(x) for x in args.bbox.split(","))
        if args.bbox
        else None
    )
    if bbox is not None and len(bbox) != 4:
        raise SystemExit("--bbox 需 4 个数：minlon,minlat,maxlon,maxlat")

    graph = pbf_to_graph(Path(args.pbf), bbox=bbox)
    out = save_pack(graph, Path(args.out))
    print(
        f"区域路网包写出: {out}  节点 {len(graph.nodes)}，边 "
        f"{sum(len(es) for es in graph.adj.values())}"
    )


if __name__ == "__main__":
    main()