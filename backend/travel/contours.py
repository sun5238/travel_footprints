"""等高线 overlay：从 raw terrarium DEM 瓦片提等高线 GeoJSON（2D 俯视"高度信息"）。

2D 地形叠加的"高度"看得见靠三类：山影(hillshade，前端浏览器侧经 /api/dem 代理)、
等高线(本模块生成矢量)、海拔着色。本模块生成等高线：
1. 从 ``<root>/tmp/terrain_zxy``（raw terrarium，z13）按 bbox mosaic 成高程网格 + 仿射；
2. 用 matplotlib 提等高线（可靠，避免手写 marching-squares 表格错误）；
3. 折线转 [lng,lat] GeoJSON，落 ``<root>/tiles/contours.geojson``；
4. 前端把 contours.geojson 叠在山影上，随"地形"开关显隐。

纯函数：``_elev_from_tile``（terrarium PNG 解码）可测；mosaic/建线为构建时行为
（matplotlib/numpy 属 requirements-build 惰性依赖）。
"""

from __future__ import annotations

import argparse
import io
import json
import math
from pathlib import Path
from typing import Any

from .config import resolve_data_root
from .routing import load_pack
from .terrain import tile_range

TERRAIN_ZOOM = 13  # 等高线用 detail 最高的 z13（~19m）


def _elev_from_tile(blob: bytes) -> "Any":
    """terrarium PNG → 256×256 float32 高程（m）。纯函数，供测试。"""
    import numpy as np
    from PIL import Image

    img = Image.open(io.BytesIO(blob)).convert("RGB")
    a = np.asarray(img).astype(np.float32)
    return (a[..., 0] * 256.0 + a[..., 1] + a[..., 2] / 256.0) - 32768.0


def _merc_y_to_lat(yf: float) -> float:
    """[0,1] 的墨卡托 y → 纬度（度）。"""
    return math.degrees(math.atan(math.sinh(math.pi - 2.0 * math.pi * yf)))


def mosaic_dem(tiles_dir: Path, bbox: tuple[float, float, float, float], z: int = TERRAIN_ZOOM):
    """从 ``<tiles_dir>/<z>/<x>/<y>.png``（raw terrarium）读 bbox 覆盖瓦片 → (elev 网格, (dp_x, e, west, north))。

    网格行序北→南（row=0 顶）、列序西→东；仿射：lng = west + col*dp_x；lat = north + row*e（e<0）。
    """
    import numpy as np

    south, west, north, east = bbox
    x0, x1, y0, y1 = tile_range(south, west, north, east, z)
    tw, th = (x1 - x0 + 1) * 256, (y1 - y0 + 1) * 256
    elev = np.full((th, tw), np.nan, dtype=np.float32)
    base = Path(tiles_dir)
    for y in range(y0, y1 + 1):
        for x in range(x0, x1 + 1):
            png = base / str(z) / str(x) / f"{y}.png"
            if not png.exists():
                continue
            try:
                blob = png.read_bytes()
            except OSError:
                continue
            tile = _elev_from_tile(blob)
            row, col = (y - y0) * 256, (x - x0) * 256
            elev[row : row + 256, col : col + 256] = tile
    n = 1 << z
    dp_x = 360.0 / n / 256.0
    north_lat = _merc_y_to_lat(y0 / n)
    next_lat = _merc_y_to_lat((y0 + 1) / n)
    e = (next_lat - north_lat) / 256.0  # 负（行向下纬度减小）
    west_lng = -180.0 + x0 / n * 360.0
    return elev, (dp_x, e, west_lng, north_lat)


def _to_latlng(df: tuple, affine: tuple) -> list[list[float]]:
    """仿射 (dp_x,e,west,north) 把 (col,row) 折线转 [[lng,lat],...]。"""
    dp_x, e, west, north = affine
    return [[round(west + c * dp_x, 6), round(north + r * e, 6)] for c, r in df]


def _simplify(coords: list[list[float]], tol: float) -> list[list[float]]:
    """Douglas-Peucker 抽稀（度，tol≈30m→0.0003）。等高线跟随每个栅格像素，抽稀后体积大降。"""
    if len(coords) <= 2:
        return coords
    keep = [False] * len(coords)
    keep[0] = keep[-1] = True
    stack = [(0, len(coords) - 1)]
    t2 = tol * tol
    while stack:
        i, j = stack.pop()
        ax, ay = coords[i]
        bx, by = coords[j]
        dx, dy = bx - ax, by - ay
        seg2 = dx * dx + dy * dy
        far, fi = -1.0, -1
        for k in range(i + 1, j):
            px, py = coords[k]
            if seg2 > 0:
                t = ((px - ax) * dx + (py - ay) * dy) / seg2
                t = 0.0 if t < 0 else (1.0 if t > 1 else t)
                qx, qy = ax + t * dx, ay + t * dy
            else:
                qx, qy = ax, ay
            d = (px - qx) ** 2 + (py - qy) ** 2
            if d > far:
                far, fi = d, k
        if far > t2 and fi > 0:
            keep[fi] = True
            stack.append((i, fi))
            stack.append((fi, j))
    out = [c for c, k in zip(coords, keep) if k]
    return [[round(x, 5), round(y, 5)] for x, y in out]


def contour_lines(
    tiles_dir: Path,
    bbox: tuple[float, float, float, float],
    levels: list[float],
    z: int = TERRAIN_ZOOM,
) -> dict[str, Any]:
    """mosaic + 提等高线 → GeoJSON FeatureCollection。

    features：LineString（[lng,lat]），properties {ele, major}。
    """
    import numpy as np
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    elev, affine = mosaic_dem(tiles_dir, bbox, z)
    valid = ~np.isnan(elev)
    if valid.sum() == 0:
        raise ValueError("DEM 无有效高程（瓦片缺失？）")

    # matplotlib contour：数据坐标用 (col,row)；只取在数据范围内的 level
    lo, hi = np.nanmin(elev[valid]), np.nanmax(elev[valid])
    kept = [lv for lv in levels if lo <= lv <= hi]
    if not kept:
        raise ValueError(f"数据海拔 {lo:.0f}-{hi:.0f}m，与等高线 levels {levels} 无交集")
    fig, ax = plt.subplots(figsize=(1, 1), dpi=10)
    X, Y = np.meshgrid(np.arange(elev.shape[1]), np.arange(elev.shape[0]))
    cs = ax.contour(X, Y, elev, levels=kept, linewidths=0)
    plt.close(fig)

    features: list[dict[str, Any]] = []
    for idx, lv in enumerate(kept):
        for seg in cs.allsegs[idx]:
            if len(seg) < 2:
                continue
            coords = _simplify(_to_latlng(seg.tolist(), affine), 0.0003)  # ~30m 抽稀
            if len(coords) < 2:
                continue
            features.append(
                {
                    "type": "Feature",
                    "geometry": {"type": "LineString", "coordinates": coords},
                    "properties": {"ele": int(round(lv)), "major": int(lv) % 100 == 0},
                }
            )
    return {"type": "FeatureCollection", "features": features}


def _auto_levels(south: float, west: float, north: float, east: float, step: float = 50.0) -> list[float]:
    """按 bbox 粗范围造 level 列表（从 bbox 覆盖的 DEM 里进一步裁剪见 contour_lines）。"""
    start = math.floor(400 / step) * step
    end = 1300.0
    out = []
    v = start
    while v <= end:
        out.append(v)
        v += step
    return out


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="从 raw terrarium 瓦片提等高线 → contours.geojson")
    ap.add_argument("--data-root", default=None)
    ap.add_argument("--region", default="chengdu")
    ap.add_argument("--bbox", default=None, help="形如 s,w,n,e，覆盖 --region")
    ap.add_argument("--levels", default=None, help="逗号分隔高程列表（默认 400..1300 步 50，自动裁到 DEM 范围）")
    ap.add_argument("--out", default=None, help="输出 GeoJSON（默认 <root>/tiles/contours.geojson）")
    args = ap.parse_args(argv)

    root = resolve_data_root(args.data_root)
    if args.bbox:
        south, west, north, east = (float(v) for v in args.bbox.split(","))
    else:
        pack = root / "regions" / args.region / "pack.json"
        if not pack.exists():
            pack = root / "routing" / "pack.json"
        if not pack.exists():
            raise ValueError(f"路网包不存在: {pack}")
        graph = load_pack(pack)
        lats = [c[0] for c in graph.nodes.values()]
        lngs = [c[1] for c in graph.nodes.values()]
        south, west, north, east = min(lats), min(lngs), max(lats), max(lngs)
    bbox = (south, west, north, east)
    print(f"    bbox(s,w,n,e): {south:.4f}, {west:.4f}, {north:.4f}, {east:.4f}")

    tiles_dir = root / "tmp" / "terrain_zxy"
    if not tiles_dir.exists() or not any(tiles_dir.glob("*/*/*.png")):
        raise ValueError(f"缺 raw DEM 瓦片: {tiles_dir}（先跑 ./scripts/build-terrain.sh --download）")

    levels = [float(v) for v in args.levels.split(",")] if args.levels else _auto_levels(*bbox, step=100.0)
    print(f"==> 提等高线 levels={levels}（z{TERRAIN_ZOOM}）")
    fc = contour_lines(tiles_dir, bbox, levels)

    out = Path(args.out) if args.out else root / "tiles" / "contours.geojson"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(fc, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"==> 等高线写出: {out}  {out.stat().st_size / 1e6:.2f} MB  {len(fc['features'])} 段")


if __name__ == "__main__":
    main()