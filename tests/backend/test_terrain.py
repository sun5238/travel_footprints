"""3D 地形打包纯函数：Web-Mercator 瓦片切块（tile_range）。

不依赖网络/栅格库；下载与 pmtiles-convert 是构建时行为（同 test_treecover 只测纯逻辑）。
"""

from __future__ import annotations

from travel.terrain import tile_range


def test_tile_range_chengdu_z10():
    # 成都附近 bbox (30,104,31,105) 在 z10 的精确瓦片范围（手算：x 807-810, y 419-422）
    x0, x1, y0, y1 = tile_range(30.0, 104.0, 31.0, 105.0, 10)
    assert (x0, x1, y0, y1) == (807, 810, 419, 422)


def test_tile_range_refines_with_zoom():
    # 同一 bbox 在高 zoom 上瓦片数单调不减（x/y 跨度不缩小）
    lo = tile_range(30.0, 104.0, 31.0, 105.0, 11)
    hi = tile_range(30.0, 104.0, 31.0, 105.0, 12)
    assert hi[1] - hi[0] >= lo[1] - lo[0]
    assert hi[3] - hi[2] >= lo[3] - lo[2]
    # z12 范围是 z11 的大致两倍内外（粗校验即可，防算法回归）
    assert hi[1] - hi[0] >= 2 * (lo[1] - lo[0]) - 2


def test_tile_range_orders_bounds():
    # 返回的 x0<=x1、y0<=y1，且西/北在边
    x0, x1, y0, y1 = tile_range(30.0, 104.0, 31.0, 105.0, 12)
    assert x0 <= x1 and y0 <= y1


def test_tile_range_poles_safe():
    # 大范围 bbox（含跨 0 经线）不出异常、范围合理
    x0, x1, y0, y1 = tile_range(-10.0, -20.0, 10.0, 20.0, 3)
    assert 0 <= x0 <= x1 < 8 and 0 <= y0 <= y1 < 8
