"""tileserver 会话临时高档档的生命周期：启动/退出清理 + 会话内软上限 LRU 驱逐。"""

from __future__ import annotations

from travel import tileserver as ts


def _hi(root):
    return root / "tmp" / "tiles_hi"


def _put(root, cell, size):
    d = _hi(root)
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{cell}.pmtiles"
    p.write_bytes(b"x" * size)
    return p


def _use(cell, t):
    """直接写入会用时间戳（确定性），避免依赖 monotonic 分辨率。"""
    with ts._TEMP_LOCK:
        ts._TEMP_LAST_USED[cell] = t


def test_clear_temp_tiles_removes_dir_and_state(tmp_path):
    _put(tmp_path, "30.0_103.5", 10)
    _put(tmp_path, "30.5_104.0", 10)
    _use("30.0_103.5", 1.0)
    ts.clear_temp_tiles(tmp_path)
    assert not _hi(tmp_path).exists()
    assert ts._TEMP_LAST_USED == {}


def test_clear_temp_tiles_missing_dir_ok(tmp_path):
    ts.clear_temp_tiles(tmp_path)  # 不存在也不报错


def test_cap_noop_when_under(tmp_path):
    _put(tmp_path, "a", 100)
    _put(tmp_path, "b", 100)
    ts.enforce_temp_cap(tmp_path, max_bytes=1000)
    assert sorted(p.name for p in _hi(tmp_path).glob("*.pmtiles")) == ["a.pmtiles", "b.pmtiles"]


def test_cap_evicts_oldest_first(tmp_path):
    _put(tmp_path, "old", 100)
    _put(tmp_path, "mid", 100)
    _put(tmp_path, "new", 100)
    _use("old", 1.0)
    _use("mid", 2.0)
    _use("new", 3.0)
    # 上限 100 → 每步删最久未用者：先 old（余 200>100）再 mid（余 100≤100），new 保留
    ts.enforce_temp_cap(tmp_path, max_bytes=100)
    remaining = sorted(p.stem for p in _hi(tmp_path).glob("*.pmtiles"))
    assert remaining == ["new"]


def test_cap_keeps_active_cells(tmp_path):
    _put(tmp_path, "old", 100)
    _put(tmp_path, "active", 100)
    _put(tmp_path, "new", 100)
    _use("old", 1.0)
    _use("active", 2.0)  # 最久未用之外，但被保护
    _use("new", 3.0)
    ts.enforce_temp_cap(tmp_path, max_bytes=150, keep_cells={"active"})
    remaining = sorted(p.stem for p in _hi(tmp_path).glob("*.pmtiles"))
    # 驱逐 old → 200 仍 > 150 → 跳过 active（保护）→ 驱逐 new → 100 ≤ 150
    assert remaining == ["active"]


def test_cap_default_from_env(tmp_path, monkeypatch):
    monkeypatch.setenv("TILES_HI_MAX_BYTES", "150")
    _put(tmp_path, "a", 100)
    _put(tmp_path, "b", 100)
    _use("a", 1.0)
    _use("b", 2.0)
    ts.enforce_temp_cap(tmp_path)  # 不传 max_bytes → 读 env
    assert [p.stem for p in _hi(tmp_path).glob("*.pmtiles")] == ["b"]


def test_low_tier_persistent_not_touched_by_temp_clear(tmp_path):
    low = tmp_path / "regions" / "sichuan_low.pmtiles"
    low.parent.mkdir(parents=True, exist_ok=True)
    low.write_bytes(b"low")
    _put(tmp_path, "30.0_103.5", 10)
    ts.clear_temp_tiles(tmp_path)
    assert low.exists()  # 低档持久档不受临时清理影响