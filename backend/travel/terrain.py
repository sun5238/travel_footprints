"""DEM raw 瓦片下载：AWS Terrain Tiles (terrarium) → ``<数据根>/tmp/terrain_zxy/``。

数据源：AWS Terrain Tiles ``https://elevation-tiles-prod.s3.amazonaws.com/terrarium/{z}/{x}/{y}.png``
（免费匿名，z0-15，terrarium 编码的 256px DEM PNG）。

**只下 raw，不打包、不放大**：3D/2D 山影由前端经后端 ``/api/dem/{z}/{x}/{y}`` 惰性代理
（``dem.py``），本模块的下载用于**预置走廊 raw**（也作 ``dem.py`` 的本地命中层与
``slope.py``/``contours.py`` 的采样源）。垂直放大交给前端运行期 ``terrain.exaggeration``。

与 Overpass/WorldCover 同语义：用户主动下载的区域栅格，落数据根下，增量跳过已存在。
纯函数 ``tile_range``（Web-Mercator 切块）/``count_tiles`` 可测试；下载为构建时行为
（顶层不 import httpx，运行时不加载）。
"""

from __future__ import annotations

import argparse
import math
import subprocess
from pathlib import Path

from .config import resolve_data_root
from .routing import load_pack

# 数据源与默认范围。raw 层同时喂：slope.py（z13 采样）+ 后端 /api/dem 代理（前端 z≤11）。
# 故默认仍下到 z13（走廊内，量小）；前端 3D/山影只用 z≤11（~90m，省流量）。
TERRAIN_URL_TMPL = "https://elevation-tiles-prod.s3.amazonaws.com/terrarium/{z}/{x}/{y}.png"
DEFAULT_MIN_ZOOM = 10
DEFAULT_MAX_ZOOM = 13
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _lng2x(lng: float, z: int) -> int:
    n = 1 << z
    return int(math.floor((lng + 180.0) / 360.0 * n))


def _lat2y(lat: float, z: int) -> int:
    """Web-Mercator y 瓦片号（tan 溢出在 ±85°，走廊纬度内安全）。"""
    n = 1 << z
    lat_r = math.radians(lat)
    merc = math.log(math.tan(lat_r) + 1.0 / math.cos(lat_r)) / math.pi
    return int(math.floor((1.0 - merc) / 2.0 * n))


def tile_range(south: float, west: float, north: float, east: float, z: int) -> tuple[int, int, int, int]:
    """bbox(s,w,n,e) 在某 zoom 覆盖的瓦片范围 (x0, x1, y0, y1)，两端闭合。"""
    x0 = _lng2x(west, z)
    x1 = _lng2x(east, z)
    y0 = _lat2y(north, z)
    y1 = _lat2y(south, z)
    return min(x0, x1), max(x0, x1), min(y0, y1), max(y0, y1)


def _fetch(url: str, out: Path) -> bool:
    """下载一个瓦片：curl 直下（该 host 对 httpx/GDAL 不稳、curl 稳），带 curl 内建重试。"""
    if out.exists() and out.stat().st_size > 0:
        return True
    out.parent.mkdir(parents=True, exist_ok=True)
    r = subprocess.run(
        ["curl", "-sS", "--fail", "--retry", "3", "--retry-delay", "1", "--max-time", "40",
         "-o", str(out), url],
        capture_output=True,
    )
    if r.returncode == 0 and out.exists() and out.stat().st_size > 300 and out.read_bytes()[:8] == _PNG_MAGIC:
        return True
    out.unlink(missing_ok=True)
    return False


def download_terrain(
    bbox: tuple[float, float, float, float],
    tmp_dir: Path,
    min_zoom: int = DEFAULT_MIN_ZOOM,
    max_zoom: int = DEFAULT_MAX_ZOOM,
) -> tuple[int, int, list[tuple[int, int, int]]]:
    """下载 bbox 覆盖的 raw terrarium PNG 到 tmp_dir/{z}/{x}/{y}.png；返回 (总数, 成功数, 失败表)。"""
    south, west, north, east = bbox
    todo: list[tuple[int, int, int, str]] = []
    for z in range(min_zoom, max_zoom + 1):
        x0, x1, y0, y1 = tile_range(south, west, north, east, z)
        for x in range(x0, x1 + 1):
            for y in range(y0, y1 + 1):
                todo.append((z, x, y, TERRAIN_URL_TMPL.format(z=z, x=x, y=y)))
    ok, missing = 0, []
    for i, (z, x, y, url) in enumerate(todo):
        out = tmp_dir / f"{z}/{x}/{y}.png"
        if _fetch(url, out):
            ok += 1
        else:
            missing.append((z, x, y))
        if (i + 1) % 200 == 0:
            print(f"  ... {i + 1}/{len(todo)} 瓦片，成功 {ok}")
    print(f"    瓦片下载完成：{ok}/{len(todo)}")
    return len(todo), ok, missing


def count_tiles(bbox: tuple[float, float, float, float], min_zoom: int, max_zoom: int) -> int:
    """bbox 在某 zoom 区间应覆盖的瓦片总数（完整性判断用）。"""
    total = 0
    for z in range(min_zoom, max_zoom + 1):
        x0, x1, y0, y1 = tile_range(bbox[0], bbox[1], bbox[2], bbox[3], z)
        total += (x1 - x0 + 1) * (y1 - y0 + 1)
    return total


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="下载 raw terrarium DEM 瓦片（3D/2D 共用）")
    ap.add_argument("--data-root", default=None, help="数据根（默认 TRAVEL_DATA_ROOT 或 ./travel_data）")
    ap.add_argument("--region", default="chengdu", help="规划区域 id（推断 bbox，默认）")
    ap.add_argument("--bbox", default=None, help="形如 s,w,n,e，覆盖 --region")
    ap.add_argument("--min-zoom", type=int, default=DEFAULT_MIN_ZOOM)
    ap.add_argument("--max-zoom", type=int, default=DEFAULT_MAX_ZOOM)
    args = ap.parse_args(argv)

    root = resolve_data_root(args.data_root)
    if args.bbox:
        south, west, north, east = (float(v) for v in args.bbox.split(","))
    else:
        pack = root / "regions" / args.region / "pack.json"
        if not pack.exists():
            pack = root / "routing" / "pack.json"
        if not pack.exists():
            raise ValueError(f"路网包不存在: {pack}（用 --bbox 显式指定，或先构建区域包）")
        print(f"==> 载入路网包推断 bbox: {pack}")
        graph = load_pack(pack)
        lats = [c[0] for c in graph.nodes.values()]
        lngs = [c[1] for c in graph.nodes.values()]
        south, west, north, east = min(lats), min(lngs), max(lats), max(lngs)
    bbox = (south, west, north, east)
    print(f"    bbox(s,w,n,e): {south:.4f}, {west:.4f}, {north:.4f}, {east:.4f}")

    tmp_dir = root / "tmp" / "terrain_zxy"
    expected = count_tiles(bbox, args.min_zoom, args.max_zoom)
    existing = sum(1 for _ in tmp_dir.glob("*/*/*.png")) if tmp_dir.exists() else 0
    print(f"    预期瓦片 {expected}，已有 {existing}（增量下载，已存在跳过）")
    _total, ok, missing = download_terrain(bbox, tmp_dir, args.min_zoom, args.max_zoom)
    if missing:
        print(f"    警告：{len(missing)} 个瓦片下载失败（重跑本命令补齐）")
    print(f"==> raw DEM 就绪: {tmp_dir}")
    print("    前端「地形」(2D 山影) / 「3D」经后端 /api/dem 惰性代理读取，此目录为本地命中层。")


if __name__ == "__main__":
    main()