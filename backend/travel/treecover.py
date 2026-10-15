"""WorldCover 10m 土地覆盖 → 骑行"林荫分"（M5 全路网 spike，见 plan）。

数据源：ESA WorldCover 10m v200 2021。~10m 栅格，WGS84(EPSG:4326)，3°×3° 瓦片，
命名 ``N{lat0}E{lng0}``（西南角，降纬度/西经用 S/W），S3 匿名可下（~100MB/块）。
地类为离散编码，``10 = Tree cover``；其它（20 shrub/30 grass/40 crop/50 built-up/80 water）
不计入林荫。

林荫分定义（本 spike）：
  沿线某采样点周围 ~40m 方窗（5×5 px）内 tree 像素占比 = "路侧树冠密度"；
  整条路的林荫分 = 各采样点密度的均值，落 4 档（无荫/疏荫/中荫/浓荫）。
  用方窗而不是单像素，是为捕捉路侧行道树（车道上空可能不贴中心线像素）。

边界（对齐 M3 ADR-0008 §9）：WorldCover 栅格是派生数据，落数据根 ``worldcover/``，
与 Overpass/PBF 同语义的"用户主动下载的区域栅格数据"，构建后落盘（重建贵）。
本模块**不进入运行时路由权重**，不 import rasterio/numpy 于模块顶层——栅格读取
经 ``TreeCoverReader`` 惰性导入（与 pyrosm 同姿势：构建时依赖，app 不加载）。

核心可测逻辑全部纯函数化：`_resample_segment` / `shade_fraction` / `classify_shade` /
`summarize` / `network_shade_geojson` 都不碰栅格库，采样器只要求提供一个
``density(lats, lngs) -> 变长密度序列（越界→None）`` 的鸭子接口，测试注入假采样器即可。
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from .config import resolve_data_root
from .routing import RoutingGraph, haversine_km, load_pack

# 数据源端点与网格（覆盖成都走廊的瓦片已验证可达，匿名 GET，~104MB）。
WORLDCOVER_URL_TMPL = (
    "https://esa-worldcover.s3.eu-central-1.amazonaws.com/v200/2021/map/"
    "ESA_WorldCover_10m_2021_v200_{tile}_Map.tif"
)
TILE_SIZE_DEG = 3.0  # 3°×3° 瓦片网格，名字 = 西南角 lat/lng

TREE_CLASS = 10  # WorldCover 地类码：Tree cover

# 林荫分档（阈值边界实测可调；值越低越不挑——先看分布再收紧）
BUCKET_NONE = ("无荫", "#d9d9d4")
BUCKET_THIN = ("疏荫", "#b7d8a8")
BUCKET_MID = ("中荫", "#6bb25f")
BUCKET_DENSE = ("浓荫", "#1c7a2b")
BUCKET_MISSING = ("缺数据", "#8a8a8a")

# 采样几何
PATCH_RADIUS_PX = 2  # 采样点周围 ~2px（≈±20m）方窗
PATCH_SIZE = PATCH_RADIUS_PX * 2 + 1  # 5
DEFAULT_STEP_M = 25.0  # 沿线采样间距
MAX_SAMPLES_PER_SEG = 40  # 单段采样点数上限（等距插值点数 = min(max, dist/step+1)）
_BATCH = 65536  # 批量密度计算的单批点数（控制临时数组内存）


def tile_name_for(lat: float, lng: float) -> str:
    """(lat,lng) → WorldCover 3° 瓦片名（西南角网格，WGS84）。

    正纬度/东经用 N/E；负用 S/W。本项目只南下到成都（N/E），S/W 命名按同一
    网格规则推导（本模块不依赖其真实存在性）。
    """
    lat0 = int(math.floor(lat / TILE_SIZE_DEG)) * TILE_SIZE_DEG
    lng0 = int(math.floor(lng / TILE_SIZE_DEG)) * TILE_SIZE_DEG
    ns = "N" if lat0 >= 0 else "S"
    we = "E" if lng0 >= 0 else "W"
    return f"{ns}{int(abs(lat0)):02d}{we}{int(abs(lng0)):03d}"


def download_tile(tile: str, out_path: Path, timeout_s: int = 600) -> Path:
    """匿名下载 WorldCover 瓦片到 out_path（已存在非空则跳过）。

    UA/Referer 仿 overpass 浏览器头风格（S3 匿名通常不挑 UA，保留以稳妥）。
    下载后校验 TIFF magic（II\\*\\0 / MM\\0\\*），不合格删除并报错。
    """
    import httpx

    out_path.parent.mkdir(parents=True, exist_ok=True)
    if out_path.exists() and out_path.stat().st_size > 0:
        print(f"   瓦片已存在，跳过下载: {out_path.name}")
        return out_path

    url = WORLDCOVER_URL_TMPL.format(tile=tile)
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124 Safari/537.36"
        ),
    }
    print(f"==> 下载 WorldCover 瓦片 {tile} → {out_path.name}（~100MB，请耐心）")
    try:
        with httpx.stream("GET", url, headers=headers, timeout=timeout_s) as resp:
            resp.raise_for_status()
            with out_path.open("wb") as fh:
                for chunk in resp.iter_bytes(1024 * 256):
                    fh.write(chunk)
    except Exception as exc:
        out_path.unlink(missing_ok=True)
        raise ValueError(f"WorldCover 下载失败: {exc}") from exc

    magic = out_path.read_bytes()[:4]
    if magic not in (b"II*\x00", b"MM\x00*"):
        out_path.unlink(missing_ok=True)
        raise ValueError(f"下载内容不是有效 GeoTIFF（magic={magic!r}），已删除重试：{url}")
    print(f"   瓦片就绪: {out_path}  {out_path.stat().st_size / 1e6:.1f} MB")
    return out_path


def _rasterio():
    """惰性导入 rasterio；缺依赖给可读指引（仿 packbuild 的 pyrosm 缺失风格）。"""
    try:
        import rasterio  # noqa: F401
    except ImportError as exc:
        raise ValueError(
            "读取 WorldCover GeoTIFF 需要构建时依赖 rasterio（wheel 自带 GDAL）。"
            "先装：cd backend && python3.12 -m pip install --target .pylibs -r requirements-build.txt"
        ) from exc
    return rasterio


class TreeCoverReader:
    """把走廊 bbox 对应的栅格窗一次性读进内存，按点批量采样 5×5 树冠密度。

    鸭子接口（供纯函数使用）：``density(lats, lngs) -> 等长密度序列``——
    越出瓦片/窗口的采样点返回 NaN，内部 numpy 向量化、分批控制内存。
    """

    def __init__(self, tif_path: Path):
        rio = _rasterio()
        self.src = rio.open(str(tif_path))
        if self.src.count < 1:
            raise ValueError("WorldCover 栅格无波段: {tif_path}")
        self._data: Any = None  # np.uint8 (H, W)，加载后非空
        self._row0 = 0
        self._col0 = 0
        self._inv: Any = None

    def close(self) -> None:
        self.src.close()

    def read_window(self, south: float, west: float, north: float, east: float, pad_px: int = 8) -> None:
        """读 bbox(s,w,n,e) 外包的栅格窗进内存（±pad_px 保证边界 5×5 窗有数）。"""
        import numpy as np

        from rasterio.windows import Window

        src = self.src
        row_tr, col_tr = src.index(east, north)  # 窗上边（north 是最大纬度 → 行最小）
        row_bl, col_bl = src.index(west, south)  # 窗下边
        w0 = max(0, min(row_tr, row_bl) - pad_px)
        w1 = min(src.height - 1, max(row_tr, row_bl) + pad_px)
        c0 = max(0, min(col_tr, col_bl) - pad_px)
        c1 = min(src.width - 1, max(col_tr, col_bl) + pad_px)
        win = Window(col_off=c0, row_off=w0, width=c1 - c0 + 1, height=w1 - w0 + 1)
        self._data = src.read(1, window=win)
        if self._data.dtype != np.uint8:
            self._data = self._data.astype(np.uint8)
        self._row0 = int(w0)
        self._col0 = int(c0)
        self._inv = ~src.transform
        deg_per_px_y = abs(src.transform.e)  # 纬度方向 度/像素（≈111km/度）
        deg_per_px_x = abs(src.transform.a)
        rows, cols = self._data.shape
        print(
            f"   栅格窗载入: {rows}×{cols} px "
            f"({(rows - 1) * deg_per_px_y * 111.0:.1f} km 南北 × "
            f"{(cols - 1) * deg_per_px_x * 111.0:.1f} km 东西)"
        )

    @property
    def loaded(self) -> bool:
        return self._data is not None

    def density(self, lats: Sequence[float], lngs: Sequence[float]) -> Iterable[float | None]:
        """批量采样各点 5×5 树冠密度；中心越出窗口 → None（NaN）。等长经纬度序列。"""
        import numpy as np

        if not self.loaded:
            raise RuntimeError("TreeCoverReader 未 read_window，先加载栅格窗")
        np_ = np
        xs = np_.asarray(list(lngs), dtype=np.float64)
        ys = np_.asarray(list(lats), dtype=np.float64)
        out = np_.full(xs.shape[0], np.nan, dtype=np.float32)
        inv = self._inv
        cols = inv.a * xs + inv.b * ys + inv.c - self._col0
        rows = inv.d * xs + inv.e * ys + inv.f - self._row0
        cols_i = np_.rint(cols).astype(np.int64)
        rows_i = np_.rint(rows).astype(np.int64)
        H, W = self._data.shape
        inside = (rows_i >= 0) & (rows_i < H) & (cols_i >= 0) & (cols_i < W)
        rng = np_.arange(-PATCH_RADIUS_PX, PATCH_RADIUS_PX + 1)
        for lo in range(0, xs.shape[0], _BATCH):
            hi = min(lo + _BATCH, xs.shape[0])
            r_b = rows_i[lo:hi, None] + rng[None, :]  # (B, s) 每点周围行偏移
            c_b = cols_i[lo:hi, None] + rng[None, :]  # (B, s) 每点周围列偏移
            rr = r_b[:, :, None]  # (B, s, 1)
            cc = c_b[:, None, :]  # (B, 1, s)
            ok = (rr >= 0) & (rr < H) & (cc >= 0) & (cc < W)  # (B, s, s)
            vc = ok.sum(axis=(1, 2))
            patch = self._data[
                np_.clip(r_b, 0, H - 1)[:, :, None],
                np_.clip(c_b, 0, W - 1)[:, None, :],
            ]
            tree = (patch == TREE_CLASS) & ok
            tc = tree.sum(axis=(1, 2))
            dens = tc.astype(np.float32) / np_.maximum(vc.astype(np.float32), 1.0)
            out[lo:hi] = np_.where(inside[lo:hi], dens, np.nan)
        # NaN（越界）转 None，交给上层按"缺数据"处理
        return iter([None if v != v else float(v) for v in out.tolist()])


# ---- 纯函数层（不碰 rasterio/numpy，测试用假采样器） ----


def _resample_segment(
    lat1: float,
    lng1: float,
    lat2: float,
    lng2: float,
    step_m: float = DEFAULT_STEP_M,
    max_pts: int = MAX_SAMPLES_PER_SEG,
) -> list[tuple[float, float]]:
    """沿两点连线等距插值采样点（含两端，经纬线性插值；短边至少 3 点）。"""
    dist_m = haversine_km(lat1, lng1, lat2, lng2) * 1000.0
    n = max(3, min(max_pts, math.floor(dist_m / step_m) + 2))
    out: list[tuple[float, float]] = []
    for i in range(n):
        t = i / (n - 1)
        out.append((lat1 + (lat2 - lat1) * t, lng1 + (lng2 - lng1) * t))
    return out


_BATCH_SEGS = 50000  # 每批处理的边数（控制 _segment_densities 内存上界）


def _segment_densities(sampler: Any, seg_samples: list[list[tuple[float, float]]]) -> list[float | None]:
    """分批采样每段采样点密度 → 每段返回一个均值（None=该段全越界）。

    采样器只需 ``density(lats, lngs)``；真实 reader 向量化，测试用纯 Python 假采样器。
    分批处理（_BATCH_SEGS）避免全网络（成都 83 万边、百万级采样点）一次性构造
    长列表整驻内存。均值忽略越界点，语义与 shade_fraction 一致。
    """
    seg_means: list[float | None] = []
    n = len(seg_samples)
    for lo in range(0, n, _BATCH_SEGS):
        batch = seg_samples[lo : lo + _BATCH_SEGS]
        flat = [p for seg in batch for p in seg]
        if not flat:
            seg_means.extend([None] * len(batch))
            continue
        dens = list(sampler.density([p[0] for p in flat], [p[1] for p in flat]))
        idx = 0
        for seg in batch:
            chunk = dens[idx : idx + len(seg)]
            idx += len(seg)
            vals = [d for d in chunk if d is not None]
            seg_means.append((sum(vals) / len(vals)) if vals else None)
    return seg_means


def shade_fraction(density_fn: Callable[[float, float], float | None], samples: Sequence[tuple[float, float]]) -> float | None:
    """一段的树冠密度均值；采样点全越界/无有效值 → None（缺数据）。"""
    vals = [d for d in (density_fn(lat, lng) for lat, lng in samples) if d is not None]
    return (sum(vals) / len(vals)) if vals else None


def classify_shade(frac: float | None) -> tuple[str, str]:
    """林荫分 → (档名, 地图色)。"""
    if frac is None:
        return BUCKET_MISSING
    if frac >= 0.70:
        return BUCKET_DENSE
    if frac >= 0.40:
        return BUCKET_MID
    if frac >= 0.10:
        return BUCKET_THIN
    return BUCKET_NONE


def _undirected_edges(graph: RoutingGraph) -> Iterable[tuple[int, int, float, str]]:
    """去重后的无向边 (a, b, distance_m, category)——双向有向边只出一次。"""
    seen: set[tuple[int, int]] = set()
    for frm, es in graph.adj.items():
        for e in es:
            key = (frm, e.target) if frm < e.target else (e.target, frm)
            if key in seen:
                continue
            seen.add(key)
            yield key[0], key[1], e.distance_m, e.category


def network_shade_geojson(
    graph: RoutingGraph,
    sampler: Any,
    step_m: float = DEFAULT_STEP_M,
    max_pts: int = MAX_SAMPLES_PER_SEG,
    max_features: int | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """全路网每段算林荫分 → (FeatureCollection, [统计行])。

    features：无向边一条，properties = {distance_km, tree_frac, bucket, color}。
    坐标为 GeoJSON 的 [lng, lat]。统计行由 summarize 格式化（写文件/打印两用）。

    ``max_features``：全路网边数过大时（成都 83 万无向边）逐段 GeoJSON 会上百 MB，
    前端没法渲染。给定时按固定步长均匀抽样（走 stride，保留全走廊空间覆盖），
    统计仍基于抽样结果（颜色分布代表全路网）。
    """
    undirected = list(_undirected_edges(graph))
    total = len(undirected)
    sampled = False
    stride = 1
    if max_features and total > max_features:
        stride = math.ceil(total / max_features)
        undirected = undirected[::stride]
        sampled = True

    segs: list[tuple[tuple[float, float], tuple[float, float], float, str]] = []
    for a, b, dist_m, category in undirected:
        segs.append((graph.nodes[a], graph.nodes[b], dist_m, category))

    samples_per_seg = [
        _resample_segment(a[0], a[1], b[0], b[1], step_m, max_pts) for (a, b, _, _) in segs
    ]
    dense_means = _segment_densities(sampler, samples_per_seg)  # 每段一个均值（None=缺数据）

    features: list[dict[str, Any]] = []
    for (a, b, dist_m, _category), frac in zip(segs, dense_means):
        bucket, color = classify_shade(frac)
        features.append(
            {
                "type": "Feature",
                "geometry": {
                    "type": "LineString",
                    "coordinates": [[a[1], a[0]], [b[1], b[0]]],
                },
                "properties": {
                    "distance_km": round(dist_m / 1000.0, 2),
                    "tree_frac": (round(frac, 3) if frac is not None else None),
                    "bucket": bucket,
                    "color": color,
                },
            }
        )
    stats = summarize(features)
    lines = format_stats(stats)
    if sampled:
        stats["sampled_shown"] = len(features)
        stats["total_edges_all"] = total
        lines.insert(1, f"  （抽样显示 {len(features)}/{total} 段，固定步长 {stride}，分布代表全路网）")
    rc: dict[str, Any] = {"type": "FeatureCollection", "features": features}
    rc["_meta"] = {"shown": len(features), "total": total, "sampled": sampled}
    return rc, lines


def summarize(features: list[dict[str, Any]]) -> dict[str, Any]:
    """分档里程/边数统计；返回结构化 dict（也原样写 shade.stats.json）。"""
    buckets: dict[str, dict[str, float]] = {}
    km_total = 0.0
    fracs: list[float] = []
    missing_km = 0.0
    for f in features:
        p = f["properties"]
        km = p["distance_km"]
        km_total += km
        b = p["bucket"]
        if b == BUCKET_MISSING[0]:
            missing_km += km
            continue
        row = buckets.setdefault(b, {"km": 0.0, "edges": 0.0})
        row["km"] += km
        row["edges"] += 1
        if p["tree_frac"] is not None:
            fracs.append(p["tree_frac"])
    return {
        "total_km": round(km_total, 1),
        "total_edges": len(features),
        "mean_tree_frac": round(sum(fracs) / len(fracs), 3) if fracs else None,
        "missing_km": round(missing_km, 2),
        "buckets": {k: {"km": round(v["km"], 2), "edges": int(v["edges"])} for k, v in buckets.items()},
    }


def format_stats(stats: dict[str, Any]) -> list[str]:
    """统计 → 终端打印/页面上用的几行文本。"""
    lines = [
        f"全路网林荫统计：总 {stats['total_km']} km / {stats['total_edges']} 条边",
        f"  平均树冠密度 {stats['mean_tree_frac']}（0-1，越高越荫）",
    ]
    for name, color in (
        BUCKET_DENSE,
        BUCKET_MID,
        BUCKET_THIN,
        BUCKET_NONE,
    ):
        row = stats["buckets"].get(name)
        if not row:
            continue
        frac = row["km"] / stats["total_km"] * 100 if stats["total_km"] else 0
        lines.append(f"  {name} {row['km']:>7.2f} km（{frac:>5.1f}%）  {color}")
    if stats["missing_km"]:
        lines.append(f"  越界/缺数据 {stats['missing_km']} km")
    return lines


def line_shade_fraction(
    line_coords: list[list[float]],
    sampler: Any,
    step_m: float = DEFAULT_STEP_M,
    max_pts: int = MAX_SAMPLES_PER_SEG,
) -> float | None:
    """一条 GeoJSON LineString（[lng,lat]）的整体林荫分——后续接 planner/路书用。"""
    if len(line_coords) < 2:
        return None
    segments = [
        (c1, c2)
        for c1, c2 in zip(line_coords[:-1], line_coords[1:])
        if c1 != c2
    ]
    samples: list[tuple[float, float]] = []
    for c0, c1 in segments:
        samples.extend(_resample_segment(c0[1], c0[0], c1[1], c1[0], step_m, max_pts))
    dens = list(sampler.density([p[0] for p in samples], [p[1] for p in samples]))
    vals = [d for d in dens if d is not None]
    return (sum(vals) / len(vals)) if vals else None


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="WorldCover 林荫分：全路网采样 → shade.geojson + 统计")
    ap.add_argument("--data-root", default=None, help="数据根（默认 TRAVEL_DATA_ROOT 或 ./travel_data）")
    ap.add_argument("--region", default="chengdu", help="规划区域 id（读 regions/<id>/pack.json）")
    ap.add_argument("--out", default=None, help="GeoJSON 输出路径（默认 <root>/tiles/shade.geojson）")
    ap.add_argument("--tile-path", default=None, help="WorldCover 瓦片路径（默认 <root>/worldcover/<tile>.tif）")
    ap.add_argument("--download", action="store_true", help="瓦片缺失时自动下载（~104MB）")
    ap.add_argument("--step-m", type=float, default=DEFAULT_STEP_M, help="沿线采样间距（m）")
    ap.add_argument("--max-features", type=int, default=100000, help="GeoJSON 段数上限（过大时固定步长抽样；0=不抽样）")
    args = ap.parse_args(argv)

    root = resolve_data_root(args.data_root)
    pack = root / "regions" / args.region / "pack.json"
    if not pack.exists():  # 旧单区域布局兜底
        pack = root / "routing" / "pack.json"
    if not pack.exists():
        raise ValueError(f"路网包不存在: {pack}（先用 scripts/build-routing-pack.sh 构建区域包）")
    print(f"==> 载入路网包: {pack}")
    graph = load_pack(pack)
    if not graph.nodes:
        raise ValueError("路网包为空")
    print(f"    节点 {len(graph.nodes)}，有向边 {sum(len(es) for es in graph.adj.values())}")

    # 全路网 bbox（含 5×5 采样窗边距，算窗口用）
    lats = [c[0] for c in graph.nodes.values()]
    lngs = [c[1] for c in graph.nodes.values()]
    south, west, north, east = min(lats), min(lngs), max(lats), max(lngs)

    tile = tile_name_for((south + north) / 2.0, (west + east) / 2.0)
    tile_path = Path(args.tile_path) if args.tile_path else root / "worldcover" / f"{tile}.tif"
    if not tile_path.exists():
        if not args.download:
            raise ValueError(
                f"WorldCover 瓦片缺失: {tile_path}。加 --download 自动下载（~104MB）"
            )
        download_tile(tile, tile_path)

    reader = TreeCoverReader(tile_path)
    try:
        reader.read_window(south - 0.005, west - 0.005, north + 0.005, east + 0.005)
        fc, lines = network_shade_geojson(
            graph, reader, step_m=args.step_m, max_features=args.max_features
        )
    finally:
        reader.close()

    out = Path(args.out) if args.out else root / "tiles" / "shade.geojson"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(fc, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    stats = summarize(fc["features"])
    meta = fc.get("_meta") or {}
    if meta.get("sampled"):
        stats["sampled_shown"] = meta["shown"]
        stats["total_edges_all"] = meta["total"]
    stats_path = out.with_name(out.stem + ".stats.json")
    stats_path.write_text(json.dumps(stats, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"==> 林荫覆盖写出: {out}  {out.stat().st_size / 1e6:.2f} MB")
    print(f"    统计: {stats_path}")
    print("\n".join(lines))


if __name__ == "__main__":
    main()