"""terrarium 高程瓦片的**常量与 Web-Mercator 切块工具**（纯函数，无 IO）。

数据源：AWS Terrain Tiles ``https://elevation-tiles-prod.s3.amazonaws.com/terrarium/{z}/{x}/{y}.png``
（免费匿名，z0-15，terrarium 编码的 256px DEM PNG）。

**已无构建期下载**：DEM 只走运行时惰性代理（``dem.py``，本地 LRU 缓存 → 在线），
故本模块不再提供下载入口，只留下 ``dem.py``（3D/山影代理）与 ``slope.py``（剖面采样）
共用的 URL 模板、PNG 魔数、切块范围计算。
"""

from __future__ import annotations

import math

# 数据源。前端 3D/山影经后端 /api/dem 代理按需取（z8-11）；剖面采样读同一份缓存。
TERRAIN_URL_TMPL = "https://elevation-tiles-prod.s3.amazonaws.com/terrarium/{z}/{x}/{y}.png"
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


def count_tiles(bbox: tuple[float, float, float, float], min_zoom: int, max_zoom: int) -> int:
    """bbox 在某 zoom 区间应覆盖的瓦片总数（完整性判断用）。"""
    total = 0
    for z in range(min_zoom, max_zoom + 1):
        x0, x1, y0, y1 = tile_range(bbox[0], bbox[1], bbox[2], bbox[3], z)
        total += (x1 - x0 + 1) * (y1 - y0 + 1)
    return total