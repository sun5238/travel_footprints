"""Pi: 区域路网包构建（classify_highway 纯函数 + pyrosm 惰性适配 + Archive 自动载包）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from travel import osmium_tool, packbuild
from travel.corridor import corridor_bbox, line_corridor, loop_bbox, loop_corridor
from travel.packbuild import (
    classify_highway,
    corridor_polygon,
    pbf_to_graph,
    pbf_to_graph_multi,
    safety_code,
    surface_code,
)
from travel.routing import RoutingGraph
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


# ---------- 路面质量码 / 路权安全码（评分用）----------

@pytest.mark.parametrize(
    "surface,smoothness,tracktype,want",
    [
        ("asphalt", None, None, 5), ("concrete", "excellent", None, 5),
        ("paving_stones", None, None, 4), ("sett", None, None, 4),
        ("compacted", None, None, 3), ("gravel", None, None, 3),
        (None, None, "grade1", 3),
        ("ground", None, None, 2), ("grass", None, None, 2),
        (None, None, "grade3", 2),
        (None, None, "grade5", 1),
        ("asphalt", "horrible", None, 1),   # 恶劣 smoothness 下压
        ("asphalt", "very_bad", None, 2),
        ("asphalt", "fair", None, 4),
        (None, None, None, 0),              # 全缺 → 未知
    ],
)
def test_surface_code(surface, smoothness, tracktype, want):
    assert surface_code(surface, smoothness, tracktype) == want


@pytest.mark.parametrize(
    "category,tags,want",
    [
        ("cycleway", {}, 5),
        ("residential", {"bicycle_road": "yes"}, 5),
        ("path", {"segregated": "yes"}, 5),
        ("residential", {"cycleway": "lane"}, 4),
        ("residential", {"maxspeed": "30"}, 4),
        ("residential", {"maxspeed": "50"}, 3),
        ("path", {"bicycle": "designated"}, 4),
        ("service", {}, 3),
        ("tertiary", {"lit": "yes"}, 3),
        ("tertiary", {}, 2),
        ("secondary", {}, 2),
        ("primary", {}, 1),
        ("trunk", {}, 1),
    ],
)
def test_safety_code(category, tags, want):
    assert safety_code(category, tags) == want


# ---------- pyrosm 缺失时给清晰报错 ----------

def test_pbf_to_graph_without_pyrosm_raises_informative():
    import importlib.util

    if importlib.util.find_spec("pyrosm") is not None:
        pytest.skip("已装 pyrosm：缺失分支不适用（真实 PBF 集成靠用户机验证）")
    with pytest.raises(ValueError, match="pyrosm"):
        pbf_to_graph(Path("/nonexistent"))


# ---------- POI 侧车：只能从裁好的片上抽，且失败绝不阻断建图 ----------

def test_sidecar_skipped_when_not_clipped(tmp_path):
    """拿到的还是整块省 PBF（本机无 osmium）→ 跳过。

    pyrosm 不论 bbox 多小都通扫整个文件：从 107MB 省 PBF 抽要 ~22s，比建图本身还贵；
    宁可没有风景分，也不能让首次规划多等 20 秒。
    """
    from travel.graphbuild_worker import _build_sidecar_safe

    out = tmp_path / "poi.json"
    assert _build_sidecar_safe(
        Path("/big/province.osm.pbf"), out, (29.0, 99.0, 31.0, 101.0), clipped=False
    ) is False
    assert not out.exists()


def test_sidecar_failure_never_raises_and_leaves_no_file(tmp_path, monkeypatch):
    """抽取出错只降级（风景维度剔除），绝不能把建图带崩。"""
    import travel.graphbuild_worker as worker
    import travel.poi_sidecar as poi

    out = tmp_path / "poi.json"
    out.write_text("{}", encoding="utf-8")  # 模拟写到一半失败留下的半成品

    def boom(*_a, **_k):
        raise RuntimeError("pyrosm 炸了")

    monkeypatch.setattr(poi, "build_sidecar", boom)
    assert worker._build_sidecar_safe(
        Path("/x/clip_0.osm.pbf"), out, (29.0, 99.0, 31.0, 101.0), clipped=True
    ) is False
    assert not out.exists()  # 半成品不能留给父进程当"有效侧车"读


def test_sidecar_built_from_clipped_band(tmp_path, monkeypatch):
    import travel.graphbuild_worker as worker
    import travel.poi_sidecar as poi

    seen: dict = {}

    def fake_build(pbf, out, bbox=None, cell_deg=None):
        seen.update(pbf=pbf, out=out, bbox=bbox)
        Path(out).write_text("{}", encoding="utf-8")
        return Path(out)

    monkeypatch.setattr(poi, "build_sidecar", fake_build)
    out = tmp_path / "poi.json"
    band = Path("/x/clip_0.osm.pbf")
    assert worker._build_sidecar_safe(band, out, (29.0, 99.0, 31.0, 101.0), clipped=True) is True
    assert seen["pbf"] == band  # 必须用**裁好的片**，不是原始省 PBF
    assert seen["bbox"] == (29.0, 99.0, 31.0, 101.0)  # 声明走廊矩形：覆盖判断要诚实


# ---------- 走廊多边形裁剪 ----------

LAYOUT = [(30.5088, 104.0900), (30.9966, 103.6139)]  # 广都 → 都江堰南桥（斜向）

def _ring(poly: dict) -> list[list[float]]:
    return poly["features"][0]["geometry"]["coordinates"][0]


def test_corridor_polygon_bbox_aligns_with_corridor_bbox():
    """多边形要与走廊框**对齐**：太小会切掉本该有的路网，太大就白裁了。"""
    for pts, buf in ((LAYOUT, 17.7), (LAYOUT, 40.0), ([LAYOUT[0]], 15.0)):
        ring = _ring(corridor_polygon(line_corridor(pts, buf)))
        s, w, n, e = corridor_bbox(pts, buf)
        lats = [c[1] for c in ring]
        lngs = [c[0] for c in ring]
        assert abs(min(lats) - s) < 0.02 and abs(max(lats) - n) < 0.02
        assert abs(min(lngs) - w) < 0.02 and abs(max(lngs) - e) < 0.02


def test_corridor_polygon_loop_is_disc():
    ring = _ring(corridor_polygon(loop_corridor((30.5, 104.0), 25.0)))
    s, w, n, e = loop_bbox((30.5, 104.0), 25.0)
    assert abs(min(c[1] for c in ring) - s) < 0.02 and abs(max(c[1] for c in ring) - n) < 0.02
    # 圆盘：南北跨度 ≈ 东西跨度（按度换算后），不是外接正方形的四角
    assert abs((max(c[0] for c in ring) - min(c[0] for c in ring)) - (e - w)) < 0.05


def test_corridor_polygon_is_smaller_than_bbox_for_diagonal():
    """斜向走廊：多边形面积应显著小于外接矩形（这是这个优化的全部意义）。"""
    from shapely.geometry import shape

    poly = corridor_polygon(line_corridor(LAYOUT, 17.7))
    s, w, n, e = corridor_bbox(LAYOUT, 17.7)
    assert shape(poly["features"][0]["geometry"]).area < 0.6 * (n - s) * (e - w)


def test_pbf_to_graph_multi_prefers_polygon_clip(tmp_path, monkeypatch):
    """给了多边形 → 走 `-p` 裁剪，且不再让 pyrosm 按矩形二次过滤（文件已裁好）。"""
    poly = corridor_polygon(line_corridor(LAYOUT, 17.7))
    seen: dict = {}

    def fake_extract_polygon(pbf, out, polygon, strategy="complete_ways"):
        seen["polygon"] = polygon
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"")
        return out

    monkeypatch.setattr(osmium_tool, "available", lambda: True)
    monkeypatch.setattr(osmium_tool, "extract_polygon", fake_extract_polygon)
    read: dict = {}
    monkeypatch.setattr(
        packbuild, "osm_to_graph",
        lambda p, b: read.update(path=p, bbox=b) or RoutingGraph(),
    )
    pbf_to_graph_multi(
        [Path("/fake/a.osm.pbf")], bbox=(103.4, 30.3, 104.3, 31.2), workdir=tmp_path, polygon=poly,
    )
    assert seen["polygon"] is poly
    assert read["bbox"] is None  # 已按多边形裁好
    assert read["path"].name == "clip_0.osm.pbf"


def test_pbf_to_graph_multi_degrades_to_bbox_without_osmium(tmp_path, monkeypatch):
    """多边形只是提速手段：osmium 不可用时必须退回矩形裁剪，**不能**变成建不出图。"""
    monkeypatch.setattr(osmium_tool, "available", lambda: False)
    read: dict = {}
    monkeypatch.setattr(
        packbuild, "osm_to_graph",
        lambda p, b: read.update(path=p, bbox=b) or RoutingGraph(),
    )
    bbox = (103.4, 30.3, 104.3, 31.2)
    pbf_to_graph_multi(
        [Path("/fake/a.osm.pbf")], bbox=bbox, workdir=tmp_path,
        polygon=corridor_polygon(line_corridor(LAYOUT, 17.7)),
    )
    assert read["bbox"] == bbox  # 退回：整块 PBF 交给 pyrosm 按 bbox 过滤
    assert read["path"] == Path("/fake/a.osm.pbf")


# ---------- 建图子进程的 PYTHONPATH（构建期依赖只有子进程用得上）----------

def test_build_graph_subprocess_env_reaches_build_deps(monkeypatch):
    """子进程 PYTHONPATH 必须含 backend/.pylibs——pyrosm 只装在那儿。

    回归：原先只把包根拼在父进程 PYTHONPATH 前面，而 run.sh 给的是相对 backend 的
    `.:../.pylibs`（= 仓库根的**运行时** .pylibs，没有 pyrosm）。子进程 import pyrosm
    必失败，异常又被 `_ensure_corridor_graph` 吞成 None，表现为"无可用路网图"。
    另：父进程的相对条目须绝对化，否则子进程一旦不在同一 cwd 就错位。
    """
    import os
    import subprocess

    import travel.packbuild as packbuild

    seen: dict[str, str] = {}

    class _Proc:
        returncode = 1
        stderr = "boom"

    def fake_run(cmd, **kwargs):  # noqa: ANN001, ANN003
        seen.update(kwargs.get("env") or {})
        return _Proc()

    monkeypatch.setenv("PYTHONPATH", f"rel_dir{os.pathsep}/abs_dir")
    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(RuntimeError):
        packbuild.build_graph_subprocess([Path("/nonexistent.osm.pbf")], bbox=None)

    parts = seen["PYTHONPATH"].split(os.pathsep)
    backend = Path(packbuild.__file__).resolve().parents[1]
    assert str(backend) in parts
    assert str(backend / ".pylibs") in parts
    assert str(Path("rel_dir").resolve()) in parts  # 相对条目已绝对化
    assert "/abs_dir" in parts


# ---------- 区域包文件往返 + 无图报错 ----------

def test_recalc_requires_graph_without_injection(archive: Archive):
    book = archive.create_routebook("x", points=[S, E])
    with pytest.raises(ValueError, match="无可用路网"):
        archive.recalc_routebook(book["id"])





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
