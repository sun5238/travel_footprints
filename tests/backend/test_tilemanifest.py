"""区域底图 manifest（regions/index.json）读写分离 + 原子性测试。"""

from __future__ import annotations

import json

from travel import tilemanifest as tm


def _entry(rid: str, **extra) -> dict:
    base = {
        "id": rid,
        "label": "四川",
        "path": f"regions/{rid}_low.pmtiles",
        "bbox": [30.0, 103.5, 30.5, 104.0],
        "minzoom": 0,
        "maxzoom": 10,
        "profile": "cycling",
        "pbf": "pbf/asia/china/sichuan-261006.osm.pbf",
        "pbf_mtime": 1.0,
        "built_at": 2.0,
        "size_bytes": 123,
    }
    base.update(extra)
    return base


def test_missing_manifest_returns_empty(tmp_path):
    assert tm.load_manifest(tmp_path) == []


def test_upsert_appends_then_overwrites(tmp_path):
    tm.upsert_region(tmp_path, _entry("sichuan", size_bytes=1))
    tm.upsert_region(tmp_path, _entry("yunnan", label="云南"))
    regions = tm.load_manifest(tmp_path)
    assert {r["id"] for r in regions} == {"sichuan", "yunnan"}

    # 同 id 覆盖（不追加），字段更新
    tm.upsert_region(tmp_path, _entry("sichuan", size_bytes=999))
    regions = tm.load_manifest(tmp_path)
    assert len(regions) == 2
    by_id = {r["id"]: r for r in regions}
    assert by_id["sichuan"]["size_bytes"] == 999


def test_remove_region(tmp_path):
    tm.upsert_region(tmp_path, _entry("sichuan"))
    tm.upsert_region(tmp_path, _entry("yunnan"))
    tm.remove_region(tmp_path, "sichuan")
    assert [r["id"] for r in tm.load_manifest(tmp_path)] == ["yunnan"]


def test_corrupt_json_returns_empty(tmp_path):
    path = tm.manifest_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{ not json", encoding="utf-8")
    assert tm.load_manifest(tmp_path) == []


def test_wrong_version_returns_empty(tmp_path):
    path = tm.manifest_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"version": 999, "regions": [{"id": "x"}]}), encoding="utf-8")
    assert tm.load_manifest(tmp_path) == []


def test_write_is_atomic_no_tmp_residue(tmp_path):
    """upsert 后目录里只剩 index.json（无残留临时文件），且内容是合法 JSON。"""
    tm.upsert_region(tmp_path, _entry("sichuan"))
    regions_dir = tmp_path / "regions"
    names = sorted(p.name for p in regions_dir.iterdir())
    assert names == ["index.json"]
    raw = json.loads((regions_dir / "index.json").read_text(encoding="utf-8"))
    assert raw["version"] == tm.MANIFEST_VERSION
    assert raw["regions"][0]["id"] == "sichuan"


def test_upsert_requires_id(tmp_path):
    import pytest

    with pytest.raises(ValueError):
        tm.upsert_region(tmp_path, {"label": "无 id"})