"""DEM 代理：本地 raw / 缓存 / 在线 / 上限驱逐 / 离线兜底 / 预取。

不触网：``dem.fetch_online`` 一律 monkeypatch。PNG 用 256×256（体积 > 300，过 ``_valid_png``）。
"""

from __future__ import annotations

import io
import os

from PIL import Image

from travel import dem


def _terrarium_png(elev: float = 500.0, size: int = 256) -> bytes:
    """单一高程 → terrarium PNG（r=elev+32768 高 8 位、g 低 8 位、b=0）。"""
    x = int(round(elev + 32768.0))
    r, g, b = (x >> 8) & 0xFF, x & 0xFF, 0
    img = Image.new("RGB", (size, size), (r, g, b))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def _put(root, rel: str, blob: bytes):
    p = root / "tmp" / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(blob)
    return p


# ---- HTTP 契约 ----
def test_cache_hit_no_network(client, data_root, monkeypatch):
    _put(data_root, "dem_cache/10/1/1.png", _terrarium_png(1234))

    def _boom(*_a, **_k):
        raise AssertionError("本地命中不应触网")

    monkeypatch.setattr(dem, "fetch_online", _boom)
    r = client.get("/api/dem/10/1/1")
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/png"
    assert r.content[:8] == b"\x89PNG\r\n\x1a\n"
    assert r.headers.get("cache-control", "").startswith("max-age")


def test_invalid_coords_400(client):
    assert client.get("/api/dem/31/0/0").status_code == 400
    assert client.get("/api/dem/10/99999/0").status_code == 400


def test_zoom_beyond_upstream_204(client):
    assert client.get("/api/dem/20/1/1").status_code == 204


def test_offline_flat_fallback(client, monkeypatch):
    monkeypatch.setattr(dem, "fetch_online", lambda z, x, y: None)
    monkeypatch.delenv("DEM_FLAT_FALLBACK", raising=False)
    r = client.get("/api/dem/10/2/2")
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/png"
    assert r.headers.get("cache-control") == "no-store"


def test_offline_204_when_disabled(client, monkeypatch):
    monkeypatch.setattr(dem, "fetch_online", lambda z, x, y: None)
    monkeypatch.setenv("DEM_FLAT_FALLBACK", "0")
    assert client.get("/api/dem/10/3/3").status_code == 204


def test_cache_miss_then_hit(client, data_root, monkeypatch):
    blob = _terrarium_png(800)
    calls = {"n": 0}

    def _fetch(z, x, y):
        calls["n"] += 1
        return blob

    monkeypatch.setattr(dem, "fetch_online", _fetch)
    r1 = client.get("/api/dem/9/4/4")
    assert r1.status_code == 200 and r1.content == blob
    assert (data_root / "tmp" / "dem_cache" / "9" / "4" / "4.png").exists()
    r2 = client.get("/api/dem/9/4/4")
    assert r2.status_code == 200 and r2.content == blob
    assert calls["n"] == 1  # 第二次命中缓存，不再下载


def test_corrupt_cache_discarded(client, data_root, monkeypatch):
    p = data_root / "tmp" / "dem_cache" / "9" / "6" / "6.png"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"not a png")
    blob = _terrarium_png(700)
    monkeypatch.setattr(dem, "fetch_online", lambda z, x, y: blob)
    r = client.get("/api/dem/9/6/6")
    assert r.status_code == 200 and r.content == blob
    assert p.read_bytes() == blob  # 坏的已被替换


# ---- 缓存内部行为 ----
def test_mtime_touch_on_hit(client, data_root, monkeypatch):
    blob = _terrarium_png(600)
    monkeypatch.setattr(dem, "fetch_online", lambda z, x, y: blob)
    client.get("/api/dem/9/5/5")
    p = data_root / "tmp" / "dem_cache" / "9" / "5" / "5.png"
    os.utime(p, (1, 1))
    client.get("/api/dem/9/5/5")
    assert p.stat().st_mtime > 100  # 命中刷新 mtime（LRU = 最近被服务）


def test_atomic_write_no_tmp_left(data_root):
    dem.store_cached(data_root, 9, 7, 7, _terrarium_png())
    assert list((data_root / "tmp" / "dem_cache").glob("**/*.tmp.*")) == []


def test_enforce_cap_evicts_oldest(data_root):
    d = data_root / "tmp" / "dem_cache"
    for i, z in enumerate(["9", "10", "11"]):
        p = d / z / "0" / "0.png"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(_terrarium_png())
        os.utime(p, (100 + i, 100 + i))  # z9 最旧
    n = len(_terrarium_png())
    evicted = dem.enforce_dem_cap(data_root, max_bytes=2 * n + 10)
    assert evicted > 0
    assert not (d / "9" / "0" / "0.png").exists()  # 最久未服务先删
    assert (d / "11" / "0" / "0.png").exists()


def test_enforce_cap_env_override(data_root, monkeypatch):
    p = _put(data_root, "dem_cache/9/0/0.png", _terrarium_png())
    monkeypatch.setenv("DEM_CACHE_MAX_BYTES", "1")  # 极小 → 全删
    dem.enforce_dem_cap(data_root)
    assert not p.exists()


def test_enforce_cap_env_override_keeps_valid(data_root, monkeypatch):
    """驱逐只动超限的旧瓦片；上限内不动（raw 层已移除，缓存是唯一数据面）。"""
    a = _put(data_root, "dem_cache/9/0/0.png", _terrarium_png())
    b = _put(data_root, "dem_cache/10/0/0.png", _terrarium_png())
    dem.enforce_dem_cap(data_root, max_bytes=10 * len(_terrarium_png()))
    assert a.exists() and b.exists()


# ---- 预取 ----
def test_prefetch_sync_writes_tiles(data_root, monkeypatch):
    calls = {"n": 0}

    def _fetch(z, x, y):
        calls["n"] += 1
        return _terrarium_png()

    monkeypatch.setattr(dem, "fetch_online", _fetch)
    res = dem.prefetch(data_root, (30.0, 104.0, 30.2, 104.2), 8, 8)
    assert res["tiles"] >= 1
    assert calls["n"] == res["tiles"]
    assert any((data_root / "tmp" / "dem_cache").glob("8/*/*.png"))


def test_prefetch_zooms_budget_drops_top():
    _, hi, total = dem.prefetch_zooms((26.0, 97.0, 34.0, 108.0), 8, 11, budget=50)
    assert hi < 11  # 远超预算 → 从最高 zoom 砍
    assert total <= dem.count_tiles((26.0, 97.0, 34.0, 108.0), 8, hi)
    assert total == dem.count_tiles((26.0, 97.0, 34.0, 108.0), 8, hi)


def test_prefetch_endpoint(client, monkeypatch):
    monkeypatch.setattr(dem, "fetch_online", lambda z, x, y: _terrarium_png())
    r = client.post(
        "/api/dem/prefetch",
        json={"bbox": [30.0, 104.0, 30.2, 104.2], "minzoom": 8, "maxzoom": 8},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["tiles"] >= 1 and body.get("job_id")