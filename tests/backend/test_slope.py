"""路线坡度/剖面纯函数（route_grades / _pixel / sample_avg / route_profile / detect_climbs）。

不读真实瓦片：monkeypatch slope.sample / _tile_image 注入高程即可精确断言。
"""

from __future__ import annotations

from pathlib import Path

from travel import slope


class _FakeImg:
    """terrarium 编码的假瓦片图：getpixel 恒返回同一高程的 RGB。"""

    def __init__(self, ele: int):
        t = ele + 32768
        r = int(t // 256)
        self._rgb = (r, int(t - r * 256), 0)

    def getpixel(self, xy):
        return self._rgb


def test_route_grades_flat(monkeypatch):
    monkeypatch.setattr(slope, "sample", lambda lat, lng, dem_root, zooms=None: 500.0)
    g = slope.route_grades([[[100.0, 30.0], [100.01, 30.0]]], Path("."), step_m=200)
    assert len(g) >= 2
    assert all(x["grade"] == 0.0 for x in g)
    assert all(len(x["coords"]) == 2 for x in g)


def test_route_grades_climb_positive(monkeypatch):
    # 高程随经度线性上升 → 坡度为正
    monkeypatch.setattr(slope, "sample", lambda lat, lng, dem_root, zooms=None: (lng - 100.0) * 10000.0)
    g = slope.route_grades([[[100.0, 30.0], [100.01, 30.0]]], Path("."), step_m=200)
    assert all(x["grade"] > 0 for x in g)


def test_route_grades_descend_negative(monkeypatch):
    monkeypatch.setattr(slope, "sample", lambda lat, lng, dem_root, zooms=None: (100.02 - lng) * 10000.0)
    g = slope.route_grades([[[100.0, 30.0], [100.01, 30.0]]], Path("."), step_m=200)
    assert all(x["grade"] < 0 for x in g)


def test_route_grades_missing_elevation(monkeypatch):
    monkeypatch.setattr(slope, "sample", lambda lat, lng, dem_root, zooms=None: None)
    g = slope.route_grades([[[100.0, 30.0], [100.01, 30.0]]], Path("."), step_m=200)
    assert g and all(x["grade"] is None for x in g)


def test_pixel_within_tile():
    x, y, col, row = slope._pixel(30.57, 104.07, 13)
    assert 0 <= col < 256 and 0 <= row < 256
    assert 0 <= x < (1 << 13) and 0 <= y < (1 << 13)


# ---------- sample_avg（窗口平均抗噪 + terrarium 解码） ----------

def test_sample_avg_uniform(monkeypatch):
    monkeypatch.setattr(slope, "_tile_image", lambda *a, **k: _FakeImg(500))
    assert slope.sample_avg(30.57, 104.07, Path(".")) == 500.0


def test_sample_avg_missing_tile(monkeypatch):
    monkeypatch.setattr(slope, "_tile_image", lambda *a, **k: None)
    assert slope.sample_avg(30.57, 104.07, Path(".")) is None


def test_sample_avg_zoom_fallback(monkeypatch):
    """z11 瓦片缺 → 回退到 z10；返回 z10 的高程（不联网）。"""
    seen = []

    def fake_img(_root, z, _x, _y):
        seen.append(z)
        return None if z == 11 else _FakeImg(300)

    monkeypatch.setattr(slope, "_tile_image", fake_img)
    assert slope.sample_avg(30.57, 104.07, Path(".")) == 300.0
    assert seen[0] == 11 and 10 in seen  # 先试 z11，再退 z10


def test_sample_all_zooms_missing(monkeypatch):
    monkeypatch.setattr(slope, "_tile_image", lambda *a, **k: None)
    assert slope.sample(30.57, 104.07, Path(".")) is None


# ---------- route_profile（沿路线等距重采样） ----------

def test_route_profile_spacing_and_ele(monkeypatch):
    # 高程 = 经度线性 → 剖面 ele 随 d_km 单调
    monkeypatch.setattr(slope, "sample_avg", lambda lat, lng, dem_root, zooms=None, half=2: (lng - 100.0) * 10000.0)
    # 经度 100.0→100.09 约 8.6km；step 1000m → 约 9 点
    prof = slope.route_profile([[100.0, 30.0], [100.09, 30.0]], Path("."), step_m=1000.0)
    assert prof[0]["d_km"] == 0.0
    assert prof[0]["ele"] == 0.0
    ds = [p["d_km"] for p in prof]
    assert ds == sorted(ds)
    assert all(p["ele"] is not None for p in prof)
    assert prof[-1]["ele"] > prof[0]["ele"]


def _line(step_km: float, n: int, dy):
    """等距剖面：(d_km[i], ele[i])；ele 由 dy(i) 决定。"""
    d = [round(i * step_km, 3) for i in range(n)]
    e = [dy(i) for i in range(n)]
    return d, e


# ---------- box_smooth ----------

def test_box_smooth_flat_and_none():
    assert slope.box_smooth([1.0, 1.0, 1.0], 3) == [1.0, 1.0, 1.0]
    # 中间尖峰被邻域拉平
    s = slope.box_smooth([0.0, 100.0, 0.0], 3)
    assert s[1] < 100.0
    # 全 None → 全 None；None 跳过
    assert slope.box_smooth([None, None], 3) == [None, None]
    assert slope.box_smooth([None, 2.0, 4.0], 3)[2] is not None


# ---------- detect_climbs ----------

def test_detect_climbs_single_hill():
    # 0→1km 上升 +100m，随后 1→2km 下降 → 一座坡
    d, e = _line(0.1, 21, lambda i: float(min(i, 20 - i)) * 10.0)
    cl = slope.detect_climbs(d, e)
    assert len(cl) == 1
    c = cl[0]
    assert c["d0_km"] == 0.0 and c["d1_km"] == 1.0
    assert c["len_km"] == 1.0
    assert c["asc_m"] == 100
    assert c["avg_grade_pct"] == 10.0
    assert c["level"] in {"轻松", "中等", "较难", "困难"}


def test_detect_climbs_flat_none():
    d, e = _line(0.1, 21, lambda i: 100.0)
    assert slope.detect_climbs(d, e) == []


def test_detect_climbs_too_short_filtered():
    # 0.3km 上升 50m → 长度 < 0.5km 被过滤
    d = [0.0, 0.1, 0.2, 0.3]
    e = [0.0, 20.0, 35.0, 50.0]
    assert slope.detect_climbs(d, e) == []


def test_detect_climbs_two_hills():
    # 两座坡，中间大幅下降切断
    def dy(i):
        if i <= 10:
            return float(i) * 10.0        # 坡 1：0→100
        if i <= 15:
            return 100.0 - (i - 10) * 20.0  # 降到 0（>=merge_drop → 切断）
        return float(i - 10) * 10.0      # 坡 2 续升
    d, e = _line(0.1, 31, dy)
    cl = slope.detect_climbs(d, e)
    assert len(cl) == 2


def test_detect_climbs_merges_small_dip():
    # 小回落 (< merge_drop_m) 不切断 → 仍是一座坡
    def dy(i):
        if i <= 10:
            return float(i) * 10.0
        if i <= 11:
            return 95.0            # 只回落 5m
        return 95.0 + (i - 11) * 10.0
    d, e = _line(0.1, 21, dy)
    cl = slope.detect_climbs(d, e)
    assert len(cl) == 1
    assert cl[0]["d1_km"] == 2.0


def test_detect_climbs_none_gap():
    d, e = _line(0.1, 11, lambda i: float(i))
    e[5] = None
    assert slope.detect_climbs(d, e) == []