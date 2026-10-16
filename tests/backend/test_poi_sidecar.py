"""Pi: POI 侧车（分类 / 网格索引 / 运行期读取）。不依赖 pyrosm。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from travel.poi_sidecar import (
    PoiSidecar,
    build_grid,
    classify,
    geom_feature,
)


# ---------- 分类 ----------

@pytest.mark.parametrize(
    "tags,want",
    [
        ({"leisure": "park"}, ("scenery", "park")),
        ({"natural": "water"}, ("scenery", "water")),
        ({"waterway": "river"}, ("scenery", "river")),
        ({"tourism": "viewpoint"}, ("scenery", "viewpoint")),
        ({"historic": "memorial"}, ("scenery", "historic")),
        ({"boundary": "protected_area"}, ("scenery", "protected_area")),
        ({"landuse": "industrial"}, ("negative", "industrial")),
        ({"amenity": "waste_basket"}, ("negative", "waste")),
        # 负面优先：工业区即便也带其它标签也不该被当风景
        ({"landuse": "industrial", "leisure": "park"}, ("negative", "industrial")),
        ({"highway": "residential"}, None),
        ({}, None),
    ],
)
def test_classify(tags, want):
    assert classify(tags) == want


# ---------- 网格索引 ----------

def test_build_grid_places_feature_in_all_overlapping_cells():
    feats = [
        {"k": "point", "cat": "cafe", "c": [104.06, 30.66]},
        {"k": "area", "cat": "park", "c": [[104.00, 30.60], [104.20, 30.60], [104.20, 30.70], [104.00, 30.70]]},
    ]
    grid = build_grid(feats, cell_deg=0.05)
    # 点落其所在格；面跨多格（该格同时被点与面覆盖）
    assert 0 in grid["104.0500,30.6500"]
    # 面覆盖 104.00..104.20 / 30.60..30.70 → 至少 4 格
    cells_with_area = [k for k, idxs in grid.items() if 1 in idxs]
    assert len(cells_with_area) >= 4


# ---------- 几何 → 要素 ----------

def test_geom_feature_shapes():
    geom = pytest.importorskip("shapely.geometry")
    assert geom_feature(geom.Point(104.0, 30.0)) == ("point", [104.0, 30.0])
    ls = geom.LineString([(104.0, 30.0), (104.01, 30.01)])
    kind, coords = geom_feature(ls)
    assert kind == "line" and len(coords) == 2
    poly = geom.Polygon([(104.0, 30.0), (104.1, 30.0), (104.1, 30.1), (104.0, 30.1)])
    kind, coords = geom_feature(poly)
    assert kind == "area" and coords[0] == coords[-1]  # 外环闭合


# ---------- 运行期读取 ----------

def _write(path: Path, data: dict) -> Path:
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_load_missing_or_corrupt_returns_none(tmp_path: Path):
    assert PoiSidecar.load(tmp_path / "nope.json") is None
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert PoiSidecar.load(bad) is None
    empty = _write(tmp_path / "empty.json", {"v": 1})
    assert PoiSidecar.load(empty) is None


def test_features_in_dedupes_across_cells(tmp_path: Path):
    feats = [{"g": "scenery", "k": "area", "cat": "park",
              "c": [[104.00, 30.60], [104.10, 30.60], [104.10, 30.70], [104.00, 30.70]]}]
    path = _write(tmp_path / "poi.json", {
        "v": 1, "bbox": [30.5, 104.0, 30.8, 104.2], "cell_deg": 0.05,
        "grid": build_grid(feats, 0.05), "features": feats,
    })
    s = PoiSidecar.load(path)
    assert s is not None
    # 查询框跨多个格 → 同一要素只返回一次
    got = s.features_in(30.55, 104.01, 30.69, 104.09)
    assert len(got) == 1
    assert s.by_group(30.55, 104.01, 30.69, 104.09, "scenery") == got
    assert s.by_group(30.55, 104.01, 30.69, 104.09, "negative") == []


def test_aligned_with(tmp_path: Path):
    path = _write(tmp_path / "poi.json", {
        "v": 1, "bbox": [30.5, 104.0, 30.8, 104.2], "cell_deg": 0.05, "grid": {}, "features": [],
    })
    s = PoiSidecar.load(path)
    assert s is not None
    assert s.aligned_with((30.55, 104.05, 30.7, 104.1)) is True
    assert s.aligned_with((40.0, 110.0, 40.1, 110.1)) is False