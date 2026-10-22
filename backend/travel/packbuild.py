"""OSM PBF → 内存 RoutingGraph（路网图构建）。

运行期在**子进程**里调用（见 ``build_graph_subprocess`` + ``graphbuild_worker``）：
osmium 按 bbox 裁 → pyrosm 抽 highway → 组装成 CSR 数组图。pyrosm 是**构建时**依赖，
本模块惰性导入——不装 pyrosm 时仅建图受影响，其余运行期不受影响。

（不再有"区域路网包 JSON / 落盘"：图只活在进程内，见 memory `routing-graph-inmemory-csr`。）
"""

from __future__ import annotations

import json
import math
import tempfile
import threading
from pathlib import Path
from typing import Any, Mapping

from . import osmium_tool
from .corridor import _KM_PER_DEG  # 与 corridor._degs 共用同一换算，多边形才会和走廊框对齐
from .poi_sidecar import PoiSidecar  # 顶层只 import stdlib，pyrosm 在 build_sidecar 内惰性导入
from .routing import RouteEdge, RoutingGraph, haversine_km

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


# 路面 OSM 取值 → 质量码（越大越好）。见 quality 维度②。
_SURFACE_GOOD = {"asphalt", "concrete", "paved", "chipseal", "metal"}
_SURFACE_MID = {"paving_stones", "concrete:plates", "concrete:lanes", "sett",
                "bricks", "wood", "unhewn_cobblestone"}
_SURFACE_LOW = {"compacted", "fine_gravel", "gravel", "pebblestone"}
_SURFACE_RAW = {"ground", "dirt", "earth", "mud", "sand", "grass", "unpaved",
                "soil", "clay", "grass_paver"}
_SMOOTH_BAD = {"bad", "horrible", "very_horrible", "impassable"}

# 建边循环里要取的 OSM 标签列（tags_to_keep 与之对齐）。
# name 只为**标注**（"这段走的是哪条街"），不参与路由/评分；它搭的是同一次扫描顺带取，
# 不额外增加建图成本。
_EDGE_TAG_COLUMNS = (
    "name",
    "oneway", "surface", "smoothness", "tracktype", "width", "maxspeed", "lit",
    "lanes", "sidewalk", "segregated", "bicycle", "foot", "access", "motor_vehicle",
    "bicycle_road", "bridge", "tunnel", "junction", "service", "path", "cycleway",
)
# safety_code 只需要这几个（建 tags dict 时只取这些，减少每行开销）。
_SAFETY_KEYS = ("cycleway", "bicycle_road", "segregated", "bicycle", "lit", "sidewalk", "maxspeed")


def _norm_tag(v: Any) -> str | None:
    """OSM 标签值 → 小写去空白串；空/NaN/None → None。"""
    if v is None:
        return None
    if isinstance(v, float) and v != v:  # NaN
        return None
    s = str(v).strip().lower()
    return s or None


def _maxspeed_kmh(v: Any) -> float | None:
    """``maxspeed`` → km/h 数值（''/None/none → None；'walk' → 30；取前导数字）。"""
    s = _norm_tag(v)
    if not s:
        return None
    if s == "walk":
        return 30.0
    num = ""
    for ch in s:
        if ch.isdigit() or ch == ".":
            num += ch
        else:
            break
    try:
        return float(num) if num else None
    except ValueError:
        return None


def surface_code(surface: Any, smoothness: Any, tracktype: Any) -> int:
    """路面质量码（0=未知，越大越好）。

    surface 优先：asphalt/concrete/paved…=5；paving_stones/sett…=4；
    compacted/gravel…=3；ground/dirt/grass…=2。无 surface 时退 tracktype：
    grade1=3 / grade2-3=2 / grade4-5=1。smoothness 恶劣值下压（bad 族 clamp≤1、
    very_bad clamp≤2、fair 把 5 压到 4）。
    """
    surface = _norm_tag(surface)
    smoothness = _norm_tag(smoothness)
    tracktype = _norm_tag(tracktype)
    code = 0
    if surface in _SURFACE_GOOD:
        code = 5
    elif surface in _SURFACE_MID:
        code = 4
    elif surface in _SURFACE_LOW:
        code = 3
    elif surface in _SURFACE_RAW:
        code = 2
    if code == 0 and tracktype:
        if tracktype == "grade1":
            code = 3
        elif tracktype in ("grade2", "grade3"):
            code = 2
        elif tracktype in ("grade4", "grade5"):
            code = 1
    if smoothness in _SMOOTH_BAD:
        code = min(code, 1) if code else 1
    elif smoothness == "very_bad":
        code = min(code, 2) if code else 2
    elif smoothness == "fair" and code == 5:
        code = 4
    return code


def safety_code(category: str, tags: Mapping[str, Any]) -> int:
    """路权与安全码（0=未知，越大越好）。任何可路由类别都有码 → 新包维度①永不缺。

    5：cycleway / bicycle_road=yes / segregated=yes / cycleway=track；
    4：cycleway=lane 族，或 residential+maxspeed≤30，或 path/footway+bicycle=designated/yes；
    3：residential/service，或 tertiary+lit/sidewalk；
    2：secondary/tertiary；1：primary/trunk/motorway。
    """
    if not category:
        return 0
    get = lambda k: _norm_tag(tags.get(k))  # noqa: E731
    cyc = get("cycleway")
    if (category == "cycleway"
            or get("bicycle_road") == "yes"
            or get("segregated") == "yes"
            or cyc in ("track", "opposite_track")):
        return 5
    ms = _maxspeed_kmh(tags.get("maxspeed"))
    if (cyc in ("lane", "opposite_lane", "shared_lane")
            or (category == "residential" and ms is not None and ms <= 30)
            or (category in ("path", "footway") and get("bicycle") in ("designated", "yes"))):
        return 4
    if (category in ("residential", "service")
            or (category == "tertiary" and (get("lit") == "yes" or get("sidewalk") is not None))):
        return 3
    if category in ("secondary", "tertiary"):
        return 2
    if category in ("primary", "trunk", "motorway"):
        return 1
    return 3


def pbf_to_graph(pbf_path: Path, bbox: tuple[float, float, float, float] | None = None) -> RoutingGraph:
    """读**单个** OSM PBF → RoutingGraph（``pbf_to_graph_multi`` 的 1 元特例）。

    ``bbox=(minlon, minlat, maxlon, maxlat)``（pyrosm 口径）限制只取该框内路网。
    """
    return pbf_to_graph_multi([Path(pbf_path)], bbox=bbox)


def corridor_polygon(shape: dict[str, Any]) -> dict[str, Any]:
    """走廊几何描述（``corridor.line_corridor`` / ``loop_corridor``）→ WGS84 GeoJSON 多边形。

    为什么在**构建期**成形：buffer 要 shapely，而 shapely 只随 pyrosm/geopandas 装在
    ``backend/.pylibs``（构建期依赖），运行期的 ``corridor.py`` 不能依赖它——所以父进程
    只传"折线 + buffer"这种纯数据，成形发生在建图子进程里。

    经纬度不是等距坐标：先把 x 按中心纬度 ``cos`` 收缩成近似等距平面，buffer 完再变回来
    （走廊跨度几十~几百 km 内误差可忽略）。``quad_segs`` 给足圆角分辨率，免得圆帽被切成
    多边形后把路口切掉。
    """
    try:
        from shapely.affinity import scale  # type: ignore[import-untyped]
        from shapely.geometry import LineString, Point, mapping  # type: ignore[import-untyped]
    except ImportError as exc:
        raise ValueError(
            "走廊多边形裁剪需要 shapely（构建时依赖）："
            "python3 -m pip install --target backend/.pylibs -r backend/requirements-build.txt"
        ) from exc

    if "anchor" in shape:
        lat, lng = float(shape["anchor"][0]), float(shape["anchor"][1])
        geom = Point(lng, lat)
        reach_km = float(shape["radius_km"])
    else:
        pts = [(float(p[1]), float(p[0])) for p in shape["points"]]  # (lat,lng) → (lng,lat)
        geom = LineString(pts) if len(pts) >= 2 else Point(pts[0])
        reach_km = float(shape["buffer_km"])

    coslat = max(math.cos(math.radians(geom.centroid.y)), 1e-6)
    band = scale(geom, xfact=coslat, origin=(0.0, 0.0)).buffer(reach_km / _KM_PER_DEG, quad_segs=16)
    poly = scale(band, xfact=1.0 / coslat, origin=(0.0, 0.0))
    return {
        "type": "FeatureCollection",
        "features": [{"type": "Feature", "properties": {}, "geometry": mapping(poly)}],
    }


def clip_pbfs_multi(
    pbfs: list[Path],
    bbox: tuple[float, float, float, float] | None = None,
    *,
    workdir: Path | None = None,
    polygon: dict[str, Any] | None = None,
) -> tuple[Path, tuple[float, float, float, float] | None]:
    """把一/多块 PBF 裁成**一份**可读文件 → ``(read_path, py_bbox)``。

    ``bbox`` 为 pyrosm 口径 ``(minlon, minlat, maxlon, maxlat)``；``polygon`` 为 WGS84
    GeoJSON（见 :func:`corridor_polygon`），给了就优先按**多边形**裁而不是按 bbox。
    返回的 ``py_bbox`` 是**仍需交给 pyrosm 过滤**的框——已裁好时为 ``None``。

    多 PBF（跨省走廊）：先各自 ``osmium extract --strategy=complete_ways`` 裁剪，再
    ``osmium merge`` 成一份（PBF 级归并，无接缝）。跨块未给 bbox → ``ValueError``。
    单 PBF：有 osmium 时也先裁（让 pyrosm 只读小文件，提速）。

    单独抽出来是给**建图子进程**用的：它要在同一张裁片上顺手抽 POI 侧车（见
    ``graphbuild_worker``），不能只拿得到图。

    多边形是**纯提速**手段：缺 osmium 时静默退回 bbox 路径（慢但不失败）——"建不出图"和
    "建得慢"必须区分开，前者会让整条路线规划直接报无路网。
    """
    paths = [Path(p) for p in pbfs]
    if not paths:
        raise ValueError("无 PBF 可建图")
    multi = len(paths) > 1
    has_osmium = osmium_tool.available()
    if multi and not has_osmium:
        raise ValueError("跨多个 PBF 建图需要 osmium（osmium-tool）：brew install osmium-tool")

    read_path = paths[0]
    py_bbox = bbox
    wd = workdir or (Path(tempfile.gettempdir()) / "tf_osmium")
    clipped: list[Path] | None = None
    if polygon is not None and has_osmium:
        wd.mkdir(parents=True, exist_ok=True)
        clipped = [
            osmium_tool.extract_polygon(p, wd / f"clip_{i}.osm.pbf", polygon)
            for i, p in enumerate(paths)
        ]
    elif multi or (bbox is not None and has_osmium):
        if bbox is None:
            raise ValueError("多 PBF 建图必须给 bbox")
        wd.mkdir(parents=True, exist_ok=True)
        swne = (bbox[1], bbox[0], bbox[3], bbox[2])  # pyrosm 口径 → (s,w,n,e)
        clipped = [
            osmium_tool.extract(p, wd / f"clip_{i}.osm.pbf", swne) for i, p in enumerate(paths)
        ]
    if clipped is not None:
        read_path = clipped[0] if len(clipped) == 1 else osmium_tool.merge(clipped, wd / "merged.osm.pbf")
        py_bbox = None  # 已裁好，无需 pyrosm 再过滤
    return read_path, py_bbox


def pbf_to_graph_multi(
    pbfs: list[Path],
    bbox: tuple[float, float, float, float] | None = None,
    *,
    workdir: Path | None = None,
    polygon: dict[str, Any] | None = None,
) -> RoutingGraph:
    """读**一个或多个** OSM PBF → **一张无缝单图**（裁剪口径见 :func:`clip_pbfs_multi`）。

    提速要点：``keep_metadata=False`` 去时间戳三列；``tags_to_keep`` 只要用到的列；
    ``custom_filter`` 在解析期只留映射的 highway 取值——**必须显式 ``filter_type="keep"``**
    （本仓 pyrosm 里纯 dict 过滤默认 ``exclude``，不加会保留反选、静默毁图）。
    """
    read_path, py_bbox = clip_pbfs_multi(pbfs, bbox, workdir=workdir, polygon=polygon)
    return osm_to_graph(read_path, py_bbox)


# 进程内建图互斥（见 build_graph_subprocess 的串行化说明）。
_BUILD_LOCK = threading.Lock()


def build_graph_subprocess(
    pbfs: list[Path],
    bbox: tuple[float, float, float, float] | None,
    workdir: Path | None = None,
    *,
    corridor: dict[str, Any] | None = None,
) -> tuple[RoutingGraph, PoiSidecar | None]:
    """在**子进程**里建图 → 写二进制 → 父进程读回（隔离 pandas/pyrosm 的内存峰值）。

    ``corridor`` 为走廊几何描述（``corridor.line_corridor`` / ``loop_corridor``）：给定时
    子进程会把它 buffer 成带状多边形做**多边形裁剪**（比外接矩形少喂 2–3 倍数据）；缺
    shapely 等构建期依赖时自动退回按 ``bbox`` 矩形裁，不因此建不出图。

    **同时产出 POI 侧车**（``(graph, sidecar)``）：子进程从**同一张裁出来的片**上顺手抽
    风景/负面要素。这是唯一划算的抽法——pyrosm 不论 bbox 多小都要通扫整个文件，从 107MB
    省 PBF 抽要 ~22s，从已裁好的 10MB 带片抽只要 ~3.2s。侧车只服务评分，**抽失败不阻断
    建图**（返回 ``None``，风景维度自然剔除）。

    子进程退出即把建图峰值归还 OS；父进程只加载 CSR 数组（~百 MB）。
    失败抛 ``RuntimeError``（调用方按"建不出"处理）。

    进程内**串行化**：预热任务（warm）与规划请求可能同时要建走廊图——两份 pyrosm
    子进程并跑既抢 CPU（100MB PBF 通扫 ×2），又共享 osmium 工作目录（缓存/裁片
    互踩）。后到的在这里排队，先到的建完走出，后到的走 `_corridor_hit` 缓存命中，
    规划拿到现成图（而不是并发双建后一方失败 → 前端候选被误清）。
    """
    with _BUILD_LOCK:
        return _build_graph_subprocess_locked(pbfs, bbox, workdir, corridor=corridor)


def _build_graph_subprocess_locked(
    pbfs: list[Path],
    bbox: tuple[float, float, float, float] | None,
    workdir: Path | None,
    *,
    corridor: dict[str, Any] | None,
) -> tuple[RoutingGraph, PoiSidecar | None]:
    """`build_graph_subprocess` 的锁内主体（锁由调用方持有）。"""
    import os
    import shutil
    import subprocess
    import sys

    from .routing import load_graph_binary

    tmp = Path(tempfile.mkdtemp(prefix="tf_graph_"))
    out = tmp / "graph.bin"
    sidecar_path = tmp / "poi.json"
    spec_path = tmp / "spec.json"
    spec_path.write_text(
        json.dumps({
            "pbfs": [str(p) for p in pbfs],
            "bbox": list(bbox) if bbox else None,
            "corridor": corridor,
            "workdir": str(workdir) if workdir else None,
            "out": str(out),
            "sidecar_out": str(sidecar_path),
        }),
        encoding="utf-8",
    )
    pkg_parent = Path(__file__).resolve().parents[1]  # backend/
    env = dict(os.environ)
    # 子进程要同时看到三处：包根（backend/）、**构建期依赖**（backend/.pylibs，pyrosm
    # 只装在这里——运行时依赖在仓库根的 .pylibs，见 scripts/build-*.sh 的 `.:.pylibs`），
    # 以及父进程运行时的 PYTHONPATH。后者可能是**相对路径**（run.sh 的 `.:../.pylibs`
    # 是相对 backend/ 的），子进程虽继承 cwd 本可解析，但一旦 cwd 不同就错位，故绝对化。
    search = [str(pkg_parent), str(pkg_parent / ".pylibs")]
    for entry in env.get("PYTHONPATH", "").split(os.pathsep):
        if entry:
            search.append(str(Path(entry).expanduser().resolve()))
    env["PYTHONPATH"] = os.pathsep.join(search)
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "travel.graphbuild_worker", str(spec_path)],
            capture_output=True, text=True, env=env, timeout=1800,
        )
        if proc.returncode != 0 or not out.exists():
            raise RuntimeError(f"建图子进程失败：{(proc.stderr or '').strip()[-400:]}")
        # 侧车缺失不是失败：风景维度会自然剔除（见 build_sidecar 调用处）。
        return load_graph_binary(out), PoiSidecar.load(sidecar_path)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("建图子进程超时") from exc
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def osm_to_graph(pbf_path: Path, bbox: tuple[float, float, float, float] | None) -> RoutingGraph:
    """pyrosm 读一个 PBF（可选 bbox）→ RoutingGraph。"""
    try:
        import pyrosm  # type: ignore[import-not-found]  # noqa: F401  (构建时依赖，惰性导入)
    except ImportError as exc:
        raise ValueError(
            "构建路网图需要 pyrosm（构建时依赖）："
            "python3 -m pip install --target backend/.pylibs -r backend/requirements-build.txt"
            "（或在仓库根跑 ./scripts/build-tiles.sh 让其自动装）"
        ) from exc

    osm = pyrosm.OSM(
        str(pbf_path),
        bounding_box=list(bbox) if bbox else None,
        keep_metadata=False,
    )
    # pyrosm 0.13+ 删除了 get_nodes()，get_network 改为需 network_type 参数；
    # get_network(nodes=True) 返回 (node_gdf, edges)，把每条 way 切成逐段边并附
    # OSM 原生 node id（u/v 列），node_gdf 带 id/lat/lon —— 这正是建图所需的真实
    # 拓扑。network_type="all" 取**全部** ways（含 highway=cycleway 独立骑行道——
    # "walking" 会漏掉它，导致绿道/骑行道整类缺失）；运行时再按 mode 过滤。
    nodes_df, net = osm.get_network(
        "all",
        nodes=True,
        tags_to_keep=list(_EDGE_TAG_COLUMNS) + ["highway"],
        custom_filter={"highway": list(_HIGHWAY_TO_CATEGORY)},
        filter_type="keep",
    )
    return _graph_from_frames(nodes_df, net)


def _graph_from_frames(nodes_df: Any, net: Any) -> RoutingGraph:
    """把 pyrosm 的 (节点帧, 边帧) 组装成 RoutingGraph。

    用 ``.tolist()`` 取列再 zip 循环，替代 pandas ``iterrows``（每行构造 Series 的开销
    是建图的主要瓶颈）；边里程取 u/v 端点节点坐标的大圆距离（逐段边=首尾点，等价原几何口径）。
    """
    graph = RoutingGraph()
    if nodes_df is None or net is None:
        return graph

    try:
        ids = nodes_df["id"].tolist()
        lats = nodes_df["lat"].tolist()
        lons = nodes_df["lon"].tolist()
    except (KeyError, TypeError) as exc:
        raise ValueError("PBF 节点表缺少 id/lat/lon 列") from exc

    for nid, lat, lng in zip(ids, lats, lons):
        graph.add_node(int(nid), float(lat), float(lng))
    nodes = graph.nodes  # 只读外观（别名便于下方 .get）

    required = {"u", "v", "highway"}
    missing = required - set(net.columns)
    if missing:
        raise ValueError(f"PBF 网络表缺少列: {sorted(missing)}")

    n = len(net)
    u_list = net["u"].tolist()
    v_list = net["v"].tolist()
    cat_list = net["highway"].map(_HIGHWAY_TO_CATEGORY).tolist()
    cols = {c: (net[c].tolist() if c in net.columns else [None] * n) for c in _EDGE_TAG_COLUMNS}
    safe_cols = [(c, cols[c]) for c in _SAFETY_KEYS]
    surf_col, smooth_col, track_col = cols["surface"], cols["smoothness"], cols["tracktype"]
    one_col = cols["oneway"]
    name_col = cols["name"]

    for k in range(n):
        category = cat_list[k]
        if not isinstance(category, str):  # 未映射 → NaN/None
            continue
        a = int(u_list[k])
        b = int(v_list[k])
        na = nodes.get(a)
        nb = nodes.get(b)
        if na is None or nb is None:
            continue
        distance_m = round(haversine_km(na[0], na[1], nb[0], nb[1]) * 1000.0, 1)
        tags = {c: lst[k] for c, lst in safe_cols}
        sc = surface_code(surf_col[k], smooth_col[k], track_col[k])
        sf = safety_code(category, tags)
        oneway = _norm_tag(one_col[k])
        road_name = _norm_tag(name_col[k])  # 空串 → None；名字保留 OSM 原样（只去空白）
        if oneway in _ONE_WAY_REVERSE:
            graph.add_edge(b, RouteEdge(a, distance_m, category, sc, sf, road_name))
        elif oneway in _ONE_WAY_FORWARD:
            graph.add_edge(a, RouteEdge(b, distance_m, category, sc, sf, road_name))
        else:
            graph.add_edge(a, RouteEdge(b, distance_m, category, sc, sf, road_name))
            graph.add_edge(b, RouteEdge(a, distance_m, category, sc, sf, road_name))
    graph.finalize()
    return graph
