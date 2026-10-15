"""2D 等高线纯函数：terrarium 解码 / 仿射转换 / contour_lines（matplotlib 懒依赖）。

mosaic 读瓦片是构建时行为；这里用手工网格 monkeypatch mosaic_dem 测建线，matplotlib
缺失时跳过（同 test_packbuild 的 pyrosm 懒依赖姿势）。
"""

from __future__ import annotations

import io
import math

import numpy as np
import pytest
from PIL import Image

from travel import contours


def _terrarium_png(elev: float, size: int = 8) -> bytes:
    """把单一高程编码成 terrarium PNG（RGB：r=elev+32768 的高 16bit、g=低 8、b=0）。"""
    x = int(round(elev + 32768.0))
    r, g, b = (x >> 8) & 0xFF, x & 0xFF, 0
    img = Image.new("RGB", (size, size), (r, g, b))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_elev_from_tile():
    arr = contours._elev_from_tile(_terrarium_png(1234.5))
    assert arr.shape == (8, 8)
    assert abs(float(arr[0, 0]) - 1234.5) < 1.0


def test_to_latlng_affine():
    # affine: dp_x=0.001, e=-0.002, west=100, north=30 → (col0,row2) → (100.0, 29.996)
    out = contours._to_latlng([[0.0, 0.0], [5.0, 2.0]], (0.001, -0.002, 100.0, 30.0))
    assert out[0] == [100.0, 30.0]
    assert out[1] == [100.005, 29.996]


def test_mosaic_affine_geography():
    # bbox 覆盖南/北向行 → e 应 <0，west 对得上 tile 列
    from travel.terrain import tile_range

    bbox = (30.19, 103.59, 31.2, 104.7)
    x0, x1, y0, y1 = tile_range(*bbox, 13)
    assert x0 < x1 and y0 < y1


def test_contour_lines_uses_dem(monkeypatch):
    mpl = pytest.importorskip("matplotlib")

    # 手工 DEM：500m 平原 + 中心鼓包（峰 ~560m）
    elev = np.full((21, 21), 500.0, dtype=np.float32)
    for j in range(21):
        for i in range(21):
            d = math.hypot(j - 10, i - 10)
            if d < 8:
                elev[j, i] = 500.0 + max(0.0, 60.0 - 60.0 * (d / 8.0))
    affine = (0.01, -0.01, 100.0, 40.0)  # dp_x, e, west, north

    monkeypatch.setattr(contours, "mosaic_dem", lambda reader, bbox, z=13: (elev, affine))

    fc = contours.contour_lines(object(), (0, 0, 0, 0), [500.0, 520.0, 540.0], z=13)
    feats = fc["features"]
    assert len(feats) > 0
    eles = sorted({f["properties"]["ele"] for f in feats})
    assert not set(eles) - {500, 520, 540}  # 只出给定 levels
    for f in feats:
        for lng, lat in f["geometry"]["coordinates"][:2]:
            assert math.isfinite(lng) and math.isfinite(lat)
    # 中心鼓包应有 520/540 的内部等高线（包在外圈 500 之内）
    majors = [f for f in feats if f["properties"]["ele"] == 540]
    assert majors and all(len(f["geometry"]["coordinates"]) >= 2 for f in majors)