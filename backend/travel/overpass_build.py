"""Overpass JSON → 区域路网包（M3 调试期方案，ADR-0008/Pi 的等价实现）。

绕开 Geofabrik PBF + pyrosm：境内 Geofabrik 被墙、Overpass 端点受限，
但 ``overpass-api.de`` 在带浏览器头时可达。本模块把 Overpass 查询返回的
``way["highway"]...out body; (._;>;);`` JSON 直接构造为 ``RoutingGraph``，
分类/oneway 逻辑复用 ``packbuild``（与 PBF 路径同语义），输出同格式
``pack.json``，``store`` 惰性载包无感知。

数据源 §9 边界：Overpass 匿名、无账号、数据即 OSM，与"用户主动下载区域
OSM 原始数据"同语义（§7、§9），属边界内可接受外发。本路径**不全量落盘**
OSM 原始 JSON（仅用作路由包构建输入，构建后可删）；落盘的是派生的
``pack.json``（重建贵 → 落盘，§3 判据）。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .packbuild import (
    _ONE_WAY_FORWARD,
    _ONE_WAY_REVERSE,
    classify_highway,
)
from .routing import RouteEdge, RoutingGraph, haversine_km, save_pack


def overpass_json_to_graph(data: dict[str, Any]) -> RoutingGraph:
    """Overpass JSON（含 node + way）→ RoutingGraph。

    - node: ``{type:"node", id, lat, lon}`` → 图节点。
    - way: ``{type:"way", id, nodes:[...], tags:{highway, oneway, ...}}`` →
      按 ``classify_highway`` 过滤；相邻 node 间累加大圆距离为边里程；
      oneway=yes/-1 仅建单向，否则双向。
    """
    # 第一遍：收集所有 node 的坐标（Overpass 的 (._;>;); 会把 way 引用的
    # nodes 全部带出，但走廊边缘 way 可能引用 bbox 外的 node，照单全收）
    node_coords: dict[int, tuple[float, float]] = {}
    ways: list[dict[str, Any]] = []
    for el in data.get("elements", []):
        if el.get("type") == "node":
            try:
                node_coords[int(el["id"])] = (float(el["lat"]), float(el["lon"]))
            except (KeyError, TypeError, ValueError):
                continue
        elif el.get("type") == "way":
            ways.append(el)

    graph = RoutingGraph()
    for nid, (lat, lng) in node_coords.items():
        graph.add_node(nid, lat, lng)

    skipped_way_no_nodes = 0
    skipped_way_no_cat = 0
    skipped_node_missing = 0
    for way in ways:
        tags = way.get("tags") or {}
        category = classify_highway(tags.get("highway"))
        if category is None:
            skipped_way_no_cat += 1
            continue
        node_ids = way.get("nodes") or []
        if len(node_ids) < 2:
            skipped_way_no_nodes += 1
            continue

        oneway = tags.get("oneway")
        oneway_str = str(oneway).strip().lower() if oneway is not None else ""
        # 是否反转：oneway=-1 / reverse 时整条 way 方向反转
        reverse = oneway_str in _ONE_WAY_REVERSE
        forward_only = oneway_str in _ONE_WAY_FORWARD or reverse

        # 相邻 node 间逐段建边，里程用相邻 node 大圆距离累加（比 way 首尾
        # 直线距离准，弯曲 way 不致低估）。
        seq = list(reversed(node_ids)) if reverse else list(node_ids)
        for i in range(len(seq) - 1):
            a, b = int(seq[i]), int(seq[i + 1])
            ca = node_coords.get(a)
            cb = node_coords.get(b)
            if ca is None or cb is None:
                skipped_node_missing += 1
                continue
            dist_m = round(
                haversine_km(ca[0], ca[1], cb[0], cb[1]) * 1000.0, 1
            )
            if dist_m <= 0:
                continue
            if forward_only:
                graph.add_edge(a, RouteEdge(b, dist_m, category))
            else:
                graph.add_edge(a, RouteEdge(b, dist_m, category))
                graph.add_edge(b, RouteEdge(a, dist_m, category))

    if not graph.nodes:
        raise ValueError(
            "Overpass 结果为空：未拿到任何 node。检查 bbox 端点是否可达、"
            "查询是否被限速返回空 shell。"
        )

    # 诊断计数挂到 graph 上供调用方打印（不污染 RoutingGraph 契约）
    graph._build_stats = {  # type: ignore[attr-defined]
        "nodes": len(graph.nodes),
        "ways": len(ways),
        "edges": sum(len(es) for es in graph.adj.values()),
        "skipped_way_no_nodes": skipped_way_no_nodes,
        "skipped_way_no_cat": skipped_way_no_cat,
        "skipped_node_missing": skipped_node_missing,
    }
    return graph


def fetch_overpass_roads(
    bbox: tuple[float, float, float, float],
    timeout_s: int = 150,
) -> dict[str, Any]:
    """按 bbox(south, west, north, east) 从 Overpass 拉路网 JSON（匿名，浏览器头）。

    查询口径与构建一致：`way["highway"](bbox);out body;>;`。超时/空 data → 抛 ValueError，
    便于上层（region_acquirers）捕获后降级换源。
    """
    import httpx

    s, w, n, e = bbox
    query = (
        "[out:json][timeout:{t}];"
        "way[\"highway\"]({s:.4f},{w:.4f},{n:.4f},{e:.4f});out body;>;"
    ).format(s=s, w=w, n=n, e=e, t=max(30, timeout_s - 5))
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124 Safari/537.36"
        ),
        "Accept": "application/json,text/html;q=0.9,*/*;q=0.8",
        "Referer": "https://www.openstreetmap.org/",
    }
    try:
        r = httpx.post(
            "https://overpass-api.de/api/interpreter",
            data={"data": query},
            headers=headers,
            timeout=timeout_s,
        )
    except Exception as exc:
        raise ValueError(f"Overpass 请求失败: {exc}") from exc
    if r.status_code != 200:
        raise ValueError(f"Overpass 响应 {r.status_code}")
    try:
        data = r.json()
    except ValueError as exc:
        raise ValueError("Overpass 响应非 JSON") from exc
    if not data.get("elements"):
        raise ValueError("Overpass 返回空路网")
    return data


def main(argv: list[str] | None = None) -> None:
    import argparse

    ap = argparse.ArgumentParser(
        description="Overpass JSON → 区域路网包（绕开 PBF/pyrosm）"
    )
    ap.add_argument(
        "--in",
        dest="inp",
        required=True,
        help="Overpass JSON 文件（way+node，out body 后含 (._;>;); 结果）",
    )
    ap.add_argument(
        "--out",
        default="routing/pack.json",
        help="输出区域路网包路径（默认 routing/pack.json，放数据根下）",
    )
    args = ap.parse_args(argv)

    try:
        data = json.loads(Path(args.inp).read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        raise ValueError(f"Overpass JSON 不可读: {args.inp}") from exc

    graph = overpass_json_to_graph(data)
    out = save_pack(graph, Path(args.out))
    stats = getattr(graph, "_build_stats", {})
    print(
        f"区域路网包写出: {out}  节点 {stats.get('nodes', 0)}，边 "
        f"{stats.get('edges', 0)}（ways {stats.get('ways', 0)}；"
        f"跳过 无node way {stats.get('skipped_way_no_nodes', 0)}、"
        f"无category way {stats.get('skipped_way_no_cat', 0)}、"
        f"缺坐标段 {stats.get('skipped_node_missing', 0)}）"
    )


if __name__ == "__main__":
    main()
