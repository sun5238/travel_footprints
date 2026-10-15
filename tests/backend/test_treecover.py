"""M5 林荫（WorldCover 树冠）纯函数：瓦片命名 / 采样 / 林荫分 / 分档 / 全路网 GeoJSON。

不依赖 rasterio/真实瓦片：采样器注入假密度函数即可精确断言（同 test_routing.py
手工小图风格）。TreeCoverReader 的 GeoTIFF 读取属构建时栅格依赖，此处不复测——
缺 rasterio 时的懒依赖姿势见 test_packbuild 的 pyrosm 用例。
"""

from __future__ import annotations

import pytest

from travel.routing import RouteEdge, RoutingGraph
from travel.treecover import (
    BUCKET_DENSE,
    BUCKET_MID,
    BUCKET_MISSING,
    BUCKET_NONE,
    BUCKET_THIN,
    _resample_segment,
    classify_shade,
    network_shade_geojson,
    shade_fraction,
    summarize,
    tile_name_for,
)


# ---- 瓦片命名（3° 网格，成都 N/E、南/西 S/W） ----


def test_tile_name_for_china_positive():
    assert tile_name_for(30.5723, 104.0668) == "N30E102"  # 成都
    assert tile_name_for(30.0, 102.0) == "N30E102"  # 网格角点（西南角=瓦片左上）
    assert tile_name_for(29.99, 101.99) == "N27E099"  # 越出格即换瓦


def test_tile_name_for_boundaries():
    assert tile_name_for(0.0, 0.0) == "N00E000"
    assert tile_name_for(-0.5, -10.5) == "S03W012"
    assert tile_name_for(3.00001, 6.00001) == "N03E006"


# ---- 沿线采样 ----


def test_resample_includes_endpoints_and_order():
    pts = _resample_segment(30.0, 100.0, 30.0002, 100.0003, step_m=25)
    assert pts[0] == pytest.approx((30.0, 100.0))
    assert pts[-1] == pytest.approx((30.0002, 100.0003))
    lats = [p[0] for p in pts]
    lngs = [p[1] for p in pts]
    assert lats == sorted(lats)
    assert lngs == sorted(lngs)


def test_resample_short_segment_at_least_three():
    pts = _resample_segment(30.0, 100.0, 30.0001, 100.0, step_m=25)  # ~11m
    assert len(pts) == 3


def test_resample_caps_points():
    # 0.1° lng ≈ 9.6km，按 25m 间距本应 ~386 点，被 max_pts 截到 40
    pts = _resample_segment(30.0, 100.0, 30.0, 100.1, step_m=25, max_pts=40)
    assert len(pts) == 40


# ---- 林荫分（假密度函数） ----


def test_shade_fraction_constant():
    samples = [(30.0, 100.0), (30.0, 100.001)]
    assert shade_fraction(lambda la, ln: 0.0, samples) == 0.0
    assert shade_fraction(lambda la, ln: 1.0, samples) == 1.0
    assert shade_fraction(lambda la, ln: 0.25, samples) == 0.25


def test_shade_fraction_skips_out_of_range():
    samples = [(30.0, 100.0), (30.0, 100.001)]
    # 一个越界(None)、一个 0.5 → 取有效值均值 0.5；全越界 → None
    assert shade_fraction(lambda la, ln: (None if la == 30.0 and ln > 100.0005 else 0.5), samples) == 0.5
    assert shade_fraction(lambda la, ln: None, samples) is None


# ---- 分档 ----


def test_classify_shade_buckets():
    assert classify_shade(None) == BUCKET_MISSING
    assert classify_shade(0.0) == BUCKET_NONE
    assert classify_shade(0.09) == BUCKET_NONE
    assert classify_shade(0.10) == BUCKET_THIN
    assert classify_shade(0.39) == BUCKET_THIN
    assert classify_shade(0.40) == BUCKET_MID
    assert classify_shade(0.69) == BUCKET_MID
    assert classify_shade(0.70) == BUCKET_DENSE
    assert classify_shade(1.0) == BUCKET_DENSE


# ---- 全路网 GeoJSON（小图 + 假采样器） ----


class _ConstSampler:
    """假采样器：每个采样点返回同一密度；缺数据样例置 None。"""

    def __init__(self, c: float | None):
        self.c = c

    def density(self, lats, lngs):
        return [self.c for _ in lats]


def _mini_graph() -> RoutingGraph:
    g = RoutingGraph()
    for nid, (lat, lng) in enumerate([(30.0, 100.0), (30.0, 100.01), (30.0, 100.02)]):
        g.add_node(nid, lat, lng)
    for a, b, d in [(0, 1, 1000), (1, 2, 1000)]:
        g.add_edge(a, RouteEdge(b, d, "residential"))
        g.add_edge(b, RouteEdge(a, d, "residential"))
    return g


def test_network_shade_geojson_dedup_and_fields():
    fc, _lines = network_shade_geojson(_mini_graph(), _ConstSampler(0.5))
    feats = fc["features"]
    assert len(feats) == 2  # 双向有向边 4 条 → 无向 2 条
    for f in feats:
        assert f["properties"]["tree_frac"] == 0.5
        assert f["properties"]["bucket"] == BUCKET_MID[0]
        assert f["properties"]["color"] == BUCKET_MID[1]
        assert f["properties"]["distance_km"] == 1.0
    coords = feats[0]["geometry"]["coordinates"]
    assert coords == [[100.0, 30.0], [100.01, 30.0]]  # GeoJSON 是 [lng, lat]


def test_network_shade_geojson_missing_bucket():
    fc, _ = network_shade_geojson(_mini_graph(), _ConstSampler(None))
    feats = fc["features"]
    assert all(f["properties"]["tree_frac"] is None for f in feats)
    assert all(f["properties"]["bucket"] == BUCKET_MISSING[0] for f in feats)


def test_network_shade_geojson_no_sampling_at_limit():
    # _mini_graph 只有 2 条无向边，max_features=2 不触发抽样
    fc, lines = network_shade_geojson(_mini_graph(), _ConstSampler(0.5), max_features=2)
    assert len(fc["features"]) == 2
    assert fc["_meta"] == {"shown": 2, "total": 2, "sampled": False}
    assert sum("抽样" in l for l in lines) == 0  # 无抽样提示


def test_network_shade_geojson_stride_subsamples():
    # 造 5 条无向边的图 → max_features=2 → stride=3 → 保留 0、3 两条
    g = RoutingGraph()
    for nid, (lat, lng) in enumerate([(30.0, 100.0 + i * 0.01) for i in range(6)]):
        g.add_node(nid, lat, lng)
    for i in range(5):
        g.add_edge(i, RouteEdge(i + 1, 1000, "residential"))
        g.add_edge(i + 1, RouteEdge(i, 1000, "residential"))
    fc, lines = network_shade_geojson(g, _ConstSampler(0.3), max_features=2)
    assert fc["_meta"] == {"shown": 2, "total": 5, "sampled": True}
    assert len(fc["features"]) == 2
    assert any("抽样显示 2/5" in l for l in lines)


def test_summarize_buckets_and_missing():
    def _feat(bucket, km, frac):
        return {
            "properties": {
                "distance_km": km,
                "tree_frac": frac,
                "bucket": bucket,
                "color": "#000",
            }
        }

    feats = [
        _feat(BUCKET_DENSE[0], 1.0, 1.0),
        _feat(BUCKET_NONE[0], 2.0, 0.0),
        _feat(BUCKET_MISSING[0], 0.5, None),
    ]
    stats = summarize(feats)
    assert stats["total_km"] == 3.5
    assert stats["missing_km"] == 0.5
    assert stats["mean_tree_frac"] == 0.5
    assert stats["buckets"] == {
        BUCKET_DENSE[0]: {"km": 1.0, "edges": 1},
        BUCKET_NONE[0]: {"km": 2.0, "edges": 1},
    }