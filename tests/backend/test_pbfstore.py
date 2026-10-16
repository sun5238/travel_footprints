"""pbfstore：本地 PBF 发现的纯 stdlib 解析 + 按 bbox（而非文件名）定位 + 删除。

fixture 用 ``pbf_fixture.mk_osm_pbf`` 手搓最小 OSM PBF（带 HeaderBlock bbox），
不依赖 tilemaker / pyrosm / 任何 osm 库。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from pbf_fixture import mk_osm_pbf

from travel import pbfstore as ps

SICHUAN = (26.04, 97.31, 34.33, 108.55)  # (s,w,n,e)
CELL = (30.0, 103.5, 30.5, 104.0)


# ---------- read_pbf_bbox ----------

def test_read_pbf_bbox_zlib_and_raw(tmp_path):
    p1 = mk_osm_pbf(tmp_path / "a.osm.pbf", SICHUAN)
    p2 = mk_osm_pbf(tmp_path / "b.osm.pbf", CELL, raw=True)
    assert ps.read_pbf_bbox(p1) == pytest.approx(SICHUAN, abs=1e-6)
    assert ps.read_pbf_bbox(p2) == pytest.approx(CELL, abs=1e-6)


def test_read_pbf_bbox_tolerates_garbage(tmp_path):
    bad = tmp_path / "bad.pbf"
    bad.write_bytes(b"not a pbf at all" + b"\x00" * 50)
    assert ps.read_pbf_bbox(bad) is None
    empty = tmp_path / "empty.pbf"
    empty.write_bytes(b"")
    assert ps.read_pbf_bbox(empty) is None
    assert ps.read_pbf_bbox(tmp_path / "missing.pbf") is None  # 不存在 → None，不抛


# ---------- province_of / list_local ----------

def test_province_of(tmp_path):
    assert ps.province_of(tmp_path / "sichuan-261006.osm.pbf") == "sichuan"
    assert ps.province_of("beijing.osm.pbf") == "beijing"


def test_list_local_scans_nested(tmp_path):
    mk_osm_pbf(tmp_path / "pbf" / "asia" / "china" / "sichuan-261006.osm.pbf", SICHUAN)
    mk_osm_pbf(tmp_path / "pbf" / "deep" / "nested" / "weird-name.osm.pbf", CELL, raw=True)
    items = ps.list_local(tmp_path)
    rel = {i["rel_path"] for i in items}
    assert rel == {"pbf/asia/china/sichuan-261006.osm.pbf", "pbf/deep/nested/weird-name.osm.pbf"}
    assert ps.list_local(tmp_path / "nothing") == []


# ---------- find_for_bbox ----------

def test_find_for_bbox_by_coverage_not_name(tmp_path):
    """文件名/目录名任意 —— 只按 header bbox 是否包含查询框来选。"""
    mk_osm_pbf(tmp_path / "pbf" / "weird" / "whatever-999.osm.pbf", SICHUAN)
    hit = ps.find_for_bbox(tmp_path, (30.0, 104.0, 30.05, 104.15))  # 黑龙滩
    assert hit is not None and hit.name == "whatever-999.osm.pbf"
    assert ps.find_for_bbox(tmp_path, (39.8, 116.3, 40.0, 116.5)) is None  # 北京：无覆盖


def test_find_for_bbox_prefers_smallest_containing(tmp_path):
    mk_osm_pbf(tmp_path / "pbf" / "sichuan.osm.pbf", SICHUAN)
    mk_osm_pbf(tmp_path / "pbf" / "chengdu.osm.pbf", (30.4, 103.8, 30.9, 104.3), raw=True)
    # 查询落在小框内 → 取小框（更细）
    hit = ps.find_for_bbox(tmp_path, (30.5, 104.0, 30.6, 104.1))
    assert hit is not None and hit.name == "chengdu.osm.pbf"
    # 查询在大框内、小框外 → 取大框
    hit2 = ps.find_for_bbox(tmp_path, (28.0, 100.0, 28.5, 100.5))
    assert hit2 is not None and hit2.name == "sichuan.osm.pbf"


def test_find_for_bbox_single_file_without_bbox_fallback(tmp_path):
    (tmp_path / "pbf").mkdir(parents=True)
    (tmp_path / "pbf" / "opaque.osm.pbf").write_bytes(b"no header bbox here")
    assert ps.find_for_bbox(tmp_path, (30.0, 104.0, 30.1, 104.1)) is not None
    # 有多个无 bbox 文件时不再瞎猜
    (tmp_path / "pbf" / "second.osm.pbf").write_bytes(b"also opaque")
    assert ps.find_for_bbox(tmp_path, (30.0, 104.0, 30.1, 104.1)) is None


# ---------- delete ----------

def test_delete_removes_file_and_prunes_dirs(tmp_path):
    p = mk_osm_pbf(tmp_path / "pbf" / "a" / "b" / "x.osm.pbf", CELL)
    ps.delete(tmp_path, "pbf/a/b/x.osm.pbf")
    assert not p.exists()
    assert not (tmp_path / "pbf" / "a").exists()  # 空目录被清理


def test_delete_rejects_traversal_and_non_pbf(tmp_path):
    outside = tmp_path / "outside.pbf"
    outside.write_bytes(b"x")
    with pytest.raises(ValueError):
        ps.delete(tmp_path / "root", "../outside.pbf")  # 越界
    with pytest.raises(ValueError):
        ps.delete(tmp_path, "pbf/not-a-pbf.txt")

# ---------- list_intersecting / covers（跨 PBF） ----------

def test_list_intersecting_and_covers_single(tmp_path):
    mk_osm_pbf(tmp_path / "pbf" / "sichuan.osm.pbf", SICHUAN)
    mk_osm_pbf(tmp_path / "pbf" / "chengdu.osm.pbf", (30.4, 103.8, 30.9, 104.3), raw=True)
    # 单块包含 → covers 只给最合适的（小框那块）
    q = (30.5, 103.9, 30.6, 104.0)
    cov = ps.covers(tmp_path, q)
    assert len(cov) == 1 and cov[0].name == "chengdu.osm.pbf"


def test_covers_returns_multiple_when_crossing(tmp_path):
    # 两块相邻省份，走廊跨边界 → 没有单块包含 → 返回相交的多块
    mk_osm_pbf(tmp_path / "pbf" / "west.osm.pbf", (30.0, 100.0, 31.0, 104.0))
    mk_osm_pbf(tmp_path / "pbf" / "east.osm.pbf", (30.0, 104.0, 31.0, 108.0), raw=True)
    q = (30.2, 103.5, 30.8, 104.5)
    cov = ps.covers(tmp_path, q)
    assert {p.name for p in cov} == {"west.osm.pbf", "east.osm.pbf"}
    assert len(ps.list_intersecting(tmp_path, q)) == 2


def test_covers_empty_when_none(tmp_path):
    mk_osm_pbf(tmp_path / "pbf" / "far.osm.pbf", (10.0, 50.0, 11.0, 51.0))
    assert ps.covers(tmp_path, (30.0, 103.0, 31.0, 104.0)) == []
