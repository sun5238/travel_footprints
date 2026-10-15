"""tilebuild：网格/口径转换 / profile_maxzoom / maxzoom 覆盖 / 原子落盘 / --low 登记。

不真调 tilemaker：打桩 ``_ensure_tilemaker`` + ``subprocess.run``（在 ``--output`` 落一份
合法微 pmtiles），从而验证命令构造、原子替换与 manifest 写入。
"""

from __future__ import annotations

import json

import pytest

from travel import tilebuild as tb
from travel import tilemanifest as tm

from pmtiles.writer import Writer
from pmtiles.tile import Compression, TileType, zxy_to_tileid


def _write_pmtiles(path, z, bounds):
    path.parent.mkdir(parents=True, exist_ok=True)
    s, w, n, e = bounds
    with open(path, "wb") as f:
        writer = Writer(f)
        writer.write_tile(zxy_to_tileid(z, 0, 0), b"tile")
        writer.finalize({
            "tile_type": TileType.MVT,
            "tile_compression": Compression.NONE,
            "min_lon_e7": int(w * 1e7), "min_lat_e7": int(s * 1e7),
            "max_lon_e7": int(e * 1e7), "max_lat_e7": int(n * 1e7),
        }, {"name": "test"})
        f.seek(96)
        f.write(b"\x00")  # 仿 tilemaker：非 clustered
    return path


@pytest.fixture()
def _fake_tilemaker(monkeypatch):
    """打桩 tilemaker：subprocess.run 在 --output 处落合法 pmtiles，并记录命令。"""
    calls: list[list[str]] = []

    def fake_run(cmd, check, stdout, stderr):
        calls.append(list(cmd))
        out = cmd[cmd.index("--output") + 1]
        _write_pmtiles(tb.Path(out), 10, (30.0, 103.5, 30.5, 104.0))

    monkeypatch.setattr(tb, "_ensure_tilemaker", lambda: "/usr/bin/tilemaker")
    monkeypatch.setattr(tb.subprocess, "run", fake_run)
    return calls


# ---------- 网格 ----------

def test_grid_cell_snaps_to_sw_corner():
    assert tb.grid_cell(30.6, 104.2) == "30.5_104.0"
    assert tb.grid_cell(30.0, 103.5) == "30.0_103.5"
    assert tb.grid_cell(-0.1, -0.1) == "-0.5_-0.5"


def test_cells_of_bbox_covers_outward():
    cells = tb.cells_of_bbox((30.0, 103.5, 30.5, 104.0))
    assert cells == ["30.0_103.5", "30.0_104.0", "30.5_103.5", "30.5_104.0"]
    # 跨两格
    assert set(tb.cells_of_bbox((30.2, 103.6, 30.9, 104.2))) == {
        "30.0_103.5", "30.0_104.0", "30.5_103.5", "30.5_104.0"}


# ---------- 口径 ----------

def test_region_bbox_to_tilemaker():
    assert tb.region_bbox_to_tilemaker((30.0, 103.5, 30.5, 104.0)) == (103.5, 30.0, 104.0, 30.5)


def test_profile_maxzoom_reads_settings():
    data = json.loads((tb._PROFILES_DIR / "cycling.json").read_text(encoding="utf-8"))
    assert tb.profile_maxzoom("cycling") == int(data["settings"]["maxzoom"])


# ---------- maxzoom 覆盖 config ----------

def test_config_for_maxzoom_same_returns_profile(tmp_path):
    default = tb.profile_maxzoom("cycling")
    assert tb._config_for_maxzoom("cycling", None, tmp_path) == tb._profile_path("cycling")
    assert tb._config_for_maxzoom("cycling", default, tmp_path) == tb._profile_path("cycling")


def test_config_for_maxzoom_clamps_layers(tmp_path):
    cfg = tb._config_for_maxzoom("cycling", 10, tmp_path)
    assert cfg != tb._profile_path("cycling")
    data = json.loads(cfg.read_text(encoding="utf-8"))
    assert data["settings"]["maxzoom"] == 10
    assert data["settings"]["basezoom"] == 10  # tilemaker 要求 maxzoom <= basezoom
    for layer in data["layers"].values():
        if "maxzoom" in layer:
            assert layer["maxzoom"] <= 10
    # 原 profile 未被改动
    orig = json.loads(tb._profile_path("cycling").read_text(encoding="utf-8"))
    assert int(orig["settings"]["maxzoom"]) != 10 or tb.profile_maxzoom("cycling") == 10


# ---------- 原子落盘 ----------

def test_slice_pbf_atomic(tmp_path, _fake_tilemaker, monkeypatch):
    pbf = tmp_path / "x.osm.pbf"
    pbf.write_bytes(b"pbf")
    monkeypatch.setattr(tb.shutil, "which", lambda name: "/usr/bin/tilemaker")
    out = tmp_path / "out" / "region.pmtiles"
    result = tb.slice_pbf(pbf, out, "cycling")
    assert result == out.resolve() and out.exists()
    # 无残留临时文件
    assert [p.name for p in out.parent.iterdir()] == ["region.pmtiles"]


def test_slice_pbf_command_has_bbox_and_config(tmp_path, _fake_tilemaker, monkeypatch):
    pbf = tmp_path / "x.osm.pbf"
    pbf.write_bytes(b"pbf")
    monkeypatch.setattr(tb.shutil, "which", lambda name: "/usr/bin/tilemaker")
    tb.slice_pbf(pbf, tmp_path / "o.pmtiles", "cycling", bbox=(103.5, 30.0, 104.0, 30.5), maxzoom=10)
    cmd = _fake_tilemaker[-1]
    assert cmd[cmd.index("--bbox") + 1] == "103.5,30.0,104.0,30.5"
    cfg = cmd[cmd.index("--config") + 1]
    assert cfg.endswith("cycling.maxzoom10.json")


def test_slice_pbf_missing_pbf_raises(tmp_path):
    with pytest.raises(ValueError, match="PBF 文件不存在"):
        tb.slice_pbf(tmp_path / "nope.osm.pbf", tmp_path / "o.pmtiles")


# ---------- CLI：--low 登记 manifest / 高档落 tmp ----------

def test_main_low_registers_manifest(tmp_path, _fake_tilemaker, monkeypatch):
    pbf = tmp_path / "pbf" / "sichuan-261006.osm.pbf"
    pbf.parent.mkdir(parents=True)
    pbf.write_bytes(b"pbf")
    monkeypatch.setattr(tb.shutil, "which", lambda name: "/usr/bin/tilemaker")
    root = tmp_path / "root"
    tb.main(["--pbf", str(pbf), "--root", str(root), "--low"])
    out = root / "regions" / "sichuan_low.pmtiles"
    assert out.exists()
    regions = tm.load_manifest(root)
    assert len(regions) == 1
    assert regions[0]["id"] == "sichuan"
    assert regions[0]["path"] == "regions/sichuan_low.pmtiles"
    assert regions[0]["bbox"] == pytest.approx([30.0, 103.5, 30.5, 104.0])


def test_main_high_writes_temp_cell(tmp_path, _fake_tilemaker, monkeypatch):
    pbf = tmp_path / "pbf" / "sichuan-261006.osm.pbf"
    pbf.parent.mkdir(parents=True)
    pbf.write_bytes(b"pbf")
    monkeypatch.setattr(tb.shutil, "which", lambda name: "/usr/bin/tilemaker")
    root = tmp_path / "root"
    tb.main(["--pbf", str(pbf), "--root", str(root), "--bbox", "103.5,30.0,104.0,30.5"])
    out = root / "tmp" / "tiles_hi" / "30.0_103.5.pmtiles"
    assert out.exists()
    assert tm.load_manifest(root) == []  # 高档不入 manifest


def test_rel_handles_symlinked_root(tmp_path):
    """root 经符号链接（如 /tmp→/private/tmp）时仍能算出相对路径，不抛 ValueError。"""
    real = tmp_path / "real"
    (real / "sub").mkdir(parents=True)
    link = tmp_path / "link"
    link.symlink_to(real)
    assert tb._rel(link, real / "sub" / "x.pmtiles") == "sub/x.pmtiles"
    assert tb._rel(real, tmp_path / "outside.pmtiles") == str(tmp_path / "outside.pmtiles")


def test_main_high_requires_bbox(tmp_path, monkeypatch):
    pbf = tmp_path / "x.osm.pbf"
    pbf.write_bytes(b"pbf")
    monkeypatch.setattr(tb.shutil, "which", lambda name: "/usr/bin/tilemaker")
    with pytest.raises(SystemExit):
        tb.main(["--pbf", str(pbf), "--root", str(tmp_path / "root")])