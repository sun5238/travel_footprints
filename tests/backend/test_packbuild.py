"""Pi: 区域路网包构建（classify_highway 纯函数 + pyrosm 惰性适配 + Archive 自动载包）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from travel.packbuild import classify_highway, pbf_to_graph
from travel.routing import RouteEdge, RoutingGraph, load_pack, save_pack
from travel.store import Archive

S = {"name": "S", "lat": 30.0, "lng": 100.0, "pos_kind": "exact"}
E = {"name": "E", "lat": 30.0, "lng": 100.03, "pos_kind": "exact"}


# ---------- highway 分类 ----------

@pytest.mark.parametrize(
    "tag,want",
    [
        ("motorway", "motorway"), ("motorway_link", "motorway"),
        ("trunk", "trunk"), ("trunk_link", "trunk"),
        ("primary", "primary"), ("primary_link", "primary"),
        ("secondary", "secondary"), ("tertiary", "tertiary"),
        ("residential", "residential"), ("unclassified", "residential"),
        ("service", "service"),
        ("cycleway", "cycleway"),
        ("path", "path"), ("track", "track"),
        ("footway", "footway"), ("pedestrian", "footway"),
        # 补全（按 Carto 图例）：台阶/廊道/站台归步行；未知等级路归 residential
        ("steps", "footway"), ("corridor", "footway"), ("platform", "footway"),
        ("road", "residential"), ("bridleway", "path"), ("track_grade4", "track"),
        # 不参与路由
        ("construction", None), ("proposed", None), ("raceway", None),
        ("busway", None), ("bus_guideway", None), ("razed", None), ("unknown_highway", None),
    ],
)
def test_classify_highway(tag: str, want):
    assert classify_highway(tag) == want


# ---------- pyrosm 缺失时给清晰报错 ----------

def test_pbf_to_graph_without_pyrosm_raises_informative():
    import importlib.util

    if importlib.util.find_spec("pyrosm") is not None:
        pytest.skip("已装 pyrosm：缺失分支不适用（真实 PBF 集成靠用户机验证）")
    with pytest.raises(ValueError, match="pyrosm"):
        pbf_to_graph(Path("/nonexistent"))


# ---------- 区域包文件 + Archive 自动载包 ----------

def test_archive_recalc_autoloads_pack_file(data_root: Path, greenway_graph):
    """把图存为数据根 routing/pack.json，Archive 不带注入图也能重算。"""
    save_pack(greenway_graph, data_root / "routing" / "pack.json")
    archive = Archive(data_root)
    try:
        book = archive.create_routebook(
            "骑行", mode="cycling", points=[S, E]
        )
        recalced = archive.recalc_routebook(book["id"])
        assert recalced["mileage_km"] == 2.5
    finally:
        archive.close()


def test_recalc_still_requires_pack_without_file(archive: Archive):
    book = archive.create_routebook("x", points=[S, E])
    with pytest.raises(ValueError, match="未配置路网"):
        archive.recalc_routebook(book["id"])


def test_build_roundtrip_matches_source_graph(data_root: Path, greenway_graph):
    """save→load 后与源图行为一致（用 greenway 档重算验证）。"""
    save_pack(greenway_graph, data_root / "routing" / "pack.json")
    loaded = load_pack(data_root / "routing" / "pack.json")
    assert loaded.nodes == greenway_graph.nodes
    assert loaded.adj[0][0].target == 1 and loaded.adj[0][0].category == "tertiary"


def test_import_packbuild_cli_help(capfd):
    from travel.packbuild import main

    with pytest.raises(SystemExit) as exc:
        main(["--help"])
    assert exc.value.code == 0
    out, _err = capfd.readouterr()
    assert "--pbf" in out and "--out" in out

# ---------- highway 取值覆盖性（以 OSM Carto 线型图例为基准）----------

def test_highway_mapping_covers_carto_line_legend():
    """图例里的每个 highway 取值都必须被**显式处理**（映射或明确排除），不得静默漏配。"""
    from travel.packbuild import (
        _CARTO_LINE_HIGHWAYS,
        _HIGHWAY_TO_CATEGORY,
        _KNOWN_EXCLUDED,
        classify_highway,
    )

    handled = set(_HIGHWAY_TO_CATEGORY) | set(_KNOWN_EXCLUDED)
    missing = _CARTO_LINE_HIGHWAYS - handled
    assert not missing, f"Carto 图例里有未处理的 highway 取值: {sorted(missing)}"


def test_highway_mapping_targets_are_valid_categories():
    """映射到的类别必须在 routing 的权重表里存在；排除项必须返回 None。"""
    from travel.packbuild import _HIGHWAY_TO_CATEGORY, _KNOWN_EXCLUDED, classify_highway
    from travel.routing import _BASE_WEIGHT

    cats = set(_BASE_WEIGHT["driving"]) | set(_BASE_WEIGHT["cycling"]) | set(_BASE_WEIGHT["walking"])
    bad = {c for c in _HIGHWAY_TO_CATEGORY.values() if c not in cats}
    assert not bad, f"映射到的类别在 routing 权重表里不存在: {sorted(bad)}"
    for tag in _KNOWN_EXCLUDED:
        assert classify_highway(tag) is None
    # 关键类别断言：骑行道/步道/未知等级路都要被识别
    assert classify_highway("cycleway") == "cycleway"
    assert classify_highway("road") == "residential"
    assert classify_highway("steps") == "footway"
    assert classify_highway("construction") is None
