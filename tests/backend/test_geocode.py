"""geocode 模块纯函数/集成测试（无真实网络）。

测三件事：
- _dedupe_merge：同坐标两源合并、不同坐标保留
- geocode：mock httpx，并行两源中 Nominatim 抛错时 Photon 仍返回
- geocode：空 query / 全源失败 → 返回 []
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from travel import geocode as gc


def test_dedupe_merge_same_coord_merges_sources():
    a = {"name": "南桥", "display": "南桥", "lat": 31.0, "lng": 103.6, "source": "nominatim"}
    b = {"name": "南桥", "display": "南桥, 都江堰, 四川", "lat": 31.0, "lng": 103.6, "source": "photon"}
    out = gc._dedupe_merge([a, b])
    assert len(out) == 1
    assert set(out[0]["sources"]) == {"nominatim", "photon"}
    # 用 display 更长那条
    assert "都江堰" in out[0]["display"]


def test_dedupe_merge_different_coords_keep_order():
    rows = [
        {"name": "A", "display": "A", "lat": 31.0, "lng": 103.6, "source": "nominatim"},
        {"name": "B", "display": "B", "lat": 30.5, "lng": 104.0, "source": "photon"},
    ]
    out = gc._dedupe_merge(rows)
    assert len(out) == 2
    assert out[0]["name"] == "A"
    assert out[1]["name"] == "B"


def test_geocode_empty_query_returns_immediately():
    # 不发网络，空 query 直接 []
    assert asyncio.run(gc.geocode("")) == []
    assert asyncio.run(gc.geocode("   ")) == []


def test_geocode_one_source_failing_other_still_returns(monkeypatch):
    """Nominatim 抛异常 / Photon 正常 → 结果应只含 Photon，不整体崩。"""
    async def fake_nominatim(client, q, hint):
        raise RuntimeError("simulated nominatim down")

    async def fake_photon(client, q, hint):
        return [{"name": "南桥", "display": "南桥", "lat": 31.0, "lng": 103.6, "source": "photon"}]

    monkeypatch.setattr(gc, "_query_nominatim", fake_nominatim)
    monkeypatch.setattr(gc, "_query_photon", fake_photon)
    out = asyncio.run(gc.geocode("都江堰南桥", city_hint="都江堰"))
    assert len(out) == 1
    assert out[0]["source"] == "photon"
    assert out[0]["lat"] == 31.0


def test_geocode_both_sources_failing_returns_empty(monkeypatch):
    async def boom(client, q, hint):
        raise RuntimeError("boom")

    monkeypatch.setattr(gc, "_query_nominatim", boom)
    monkeypatch.setattr(gc, "_query_photon", boom)
    out = asyncio.run(gc.geocode("不存在"))
    assert out == []


def test_geocode_merges_both_sources_in_order(monkeypatch):
    async def fake_nominatim(client, q, hint):
        return [{"name": "南桥", "display": "南桥, 都江堰", "lat": 31.0, "lng": 103.6, "source": "nominatim"}]

    async def fake_photon(client, q, hint):
        return [{"name": "南桥", "display": "南桥", "lat": 31.0, "lng": 103.6, "source": "photon"}]

    monkeypatch.setattr(gc, "_query_nominatim", fake_nominatim)
    monkeypatch.setattr(gc, "_query_photon", fake_photon)
    out = asyncio.run(gc.geocode("都江堰南桥"))
    assert len(out) == 1
    assert set(out[0]["sources"]) == {"nominatim", "photon"}


def test_geocode_passes_city_hint_to_sources(monkeypatch):
    """城市名提示透传：city_hint='都江堰' 不写死 q，仅作 Nominatim/Photon 搜索偏好。"""
    seen = {}

    async def fake_nominatim(client, q, hint):
        seen["q"] = q
        seen["hint"] = hint
        return [{"name": "南桥", "display": "南桥, 都江堰", "lat": 31.0, "lng": 103.6, "source": "nominatim"}]

    async def fake_photon(client, q, hint):
        seen["p_hint"] = hint
        return [{"name": "南桥", "display": "南桥", "lat": 31.0, "lng": 103.6, "source": "photon"}]

    monkeypatch.setattr(gc, "_query_nominatim", fake_nominatim)
    monkeypatch.setattr(gc, "_query_photon", fake_photon)
    out = asyncio.run(gc.geocode("南桥", city_hint="都江堰"))
    assert out
    assert seen["q"].startswith("南桥")
    assert seen["hint"] == "都江堰"
    assert seen["p_hint"] == "都江堰"


def test_geocode_truncates_to_max(monkeypatch):
    """两源各返 8 条、不重合 → 合并 16 条被截到 MAX_RESULTS=8。"""
    rows_n = [{"name": f"N{i}", "display": f"N{i}", "lat": 31.0 + i * 0.001, "lng": 103.6, "source": "nominatim"} for i in range(8)]
    rows_p = [{"name": f"P{i}", "display": f"P{i}", "lat": 30.0 + i * 0.001, "lng": 104.0, "source": "photon"} for i in range(8)]

    async def fn(client, q, hint): return rows_n
    async def fp(client, q, hint): return rows_p
    monkeypatch.setattr(gc, "_query_nominatim", fn)
    monkeypatch.setattr(gc, "_query_photon", fp)
    out = asyncio.run(gc.geocode("x"))
    assert len(out) == gc.MAX_RESULTS


def test_ip_geo_success(monkeypatch):
    """ip_geo mock 成功 → 返回城市 + 坐标。"""
    async def fake_get(self, url, headers=None):
        class FakeResp:
            status_code = 200
            def json(self):
                return {"status": "success", "countryCode": "CN", "city": "北京",
                        "regionName": "北京市", "lat": 39.9, "lon": 116.4, "query": "127.0.0.1"}
            def raise_for_status(self):
                return None
        return FakeResp()

    monkeypatch.setattr(gc.httpx.AsyncClient, "get", fake_get)
    out = asyncio.run(gc.ip_geo())
    assert out is not None
    assert out["city"] == "北京"
    assert out["lat"] == 39.9


def test_ip_geo_failure_returns_none(monkeypatch):
    async def boom(self, url, headers=None):
        raise RuntimeError("offline")

    monkeypatch.setattr(gc.httpx.AsyncClient, "get", boom)
    out = asyncio.run(gc.ip_geo())
    assert out is None


def _rev_resp(status=200, payload=None):
    class R:
        def raise_for_status(self):
            if status != 200:
                raise RuntimeError("bad")
        def json(self):
            return payload
    return R()


def test_reverse_geocode_names_by_road(monkeypatch):
    async def fake_get(self, url, params=None, headers=None):
        return _rev_resp(payload={
            "display_name": "南桥, 南街, 美丽新城, 灌口街道, 都江堰市, 成都市, 四川省, 中国",
            "address": {"road": "南街", "neighbourhood": "美丽新城", "suburb": "灌口街道",
                        "city": "都江堰市", "postcode": "611830", "country": "中国"},
        })
    monkeypatch.setattr(gc.httpx.AsyncClient, "get", fake_get)
    out = asyncio.run(gc.reverse_geocode(30.999, 103.614))
    assert out is not None
    assert out["name"] == "南桥"          # 具名要素优先（display 首段），不再宽泛给 road
    assert "都江堰" in out["display"]


def test_reverse_geocode_road_with_house_number(monkeypatch):
    async def fake_get(self, url, params=None, headers=None):
        return _rev_resp(payload={
            "display_name": "雅和南二路, 双流区, 成都市",
            "address": {"road": "雅和南二路", "house_number": "88", "city": "成都市"},
        })
    monkeypatch.setattr(gc.httpx.AsyncClient, "get", fake_get)
    out = asyncio.run(gc.reverse_geocode(30.513, 104.073))
    # 首段=road 时（无独立具名要素）退回 road+门牌，给出邮政级精准
    assert out["name"] == "雅和南二路 88"


def test_reverse_geocode_fallback_no_address(monkeypatch):
    async def fake_get(self, url, params=None, headers=None):
        return _rev_resp(payload={"display_name": "某地, 某市", "address": {}})
    monkeypatch.setattr(gc.httpx.AsyncClient, "get", fake_get)
    out = asyncio.run(gc.reverse_geocode(1, 2))
    assert out["name"] == "某地"


def test_reverse_geocode_failure_returns_none(monkeypatch):
    async def boom(self, url, params=None, headers=None):
        raise RuntimeError("offline")
    monkeypatch.setattr(gc.httpx.AsyncClient, "get", boom)
    assert asyncio.run(gc.reverse_geocode(1, 2)) is None
    assert asyncio.run(gc.reverse_geocode(None, None)) is None  # null 坐标不回退


def _ele_resp_openmeteo(elevations):
    class R:
        def raise_for_status(self): return None
        def json(self):
            return {"elevation": list(elevations)}
    return R()


def _ele_resp_opentopo(elevations):
    class R:
        def raise_for_status(self): return None
        def json(self):
            return {"results": [{"elevation": e} for e in elevations]}
    return R()


def test_fetch_elevations_open_meteo_primary(monkeypatch):
    """主源 open-meteo：latitude/longitude 逗号批量，形状对齐返回。"""
    got = {}

    async def fake_get(self, url, params=None, headers=None):
        got["url"] = url
        got["params"] = params
        return _ele_resp_openmeteo([500, 510, None])
    monkeypatch.setattr(gc.httpx.AsyncClient, "get", fake_get)
    out = asyncio.run(gc.fetch_elevations([(30.5, 104.0), (30.6, 104.1), (30.7, 104.2)]))
    assert out == [500.0, 510.0, None]
    assert got["url"] == gc.OPEN_METEO_URL
    assert got["params"]["latitude"] == "30.50000,30.60000,30.70000"
    assert got["params"]["longitude"] == "104.00000,104.10000,104.20000"


def test_fetch_elevations_chunks_over_100(monkeypatch):
    """批量上限 100：150 点 → 两次请求，拼接对齐。"""
    calls = {"n": 0}

    async def fake_get(self, url, params=None, headers=None):
        calls["n"] += 1
        return _ele_resp_openmeteo([100] * len(params["latitude"].split(",")))
    monkeypatch.setattr(gc.httpx.AsyncClient, "get", fake_get)
    out = asyncio.run(gc.fetch_elevations([(30.0 + i * 0.001, 104.0) for i in range(150)]))
    assert calls["n"] == 2
    assert out == [100.0] * 150


def test_fetch_elevations_falls_back_to_opentopo(monkeypatch):
    """open-meteo 挂 → 回退 OpenTopoData，契约不变。"""
    got = {}

    async def fake_get(self, url, params=None, headers=None):
        if "open-meteo" in url:
            raise RuntimeError("open-meteo down")
        got["locations"] = params["locations"]
        return _ele_resp_opentopo([500, 510])
    monkeypatch.setattr(gc.httpx.AsyncClient, "get", fake_get)
    out = asyncio.run(gc.fetch_elevations([(30.5, 104.0), (30.6, 104.1)]))
    assert out == [500.0, 510.0]
    assert got["locations"] == "30.50000,104.00000|30.60000,104.10000"


def test_fetch_elevations_open_meteo_malformed_falls_back(monkeypatch):
    """open-meteo 200 但形状不对（无 elevation 列表）→ 回退而不是返回假数据。"""
    class R:
        def raise_for_status(self): return None
        def json(self): return {"error": "bogus"}

    async def fake_get(self, url, params=None, headers=None):
        return R() if "open-meteo" in url else _ele_resp_opentopo([500])
    monkeypatch.setattr(gc.httpx.AsyncClient, "get", fake_get)
    out = asyncio.run(gc.fetch_elevations([(30.5, 104.0)]))
    assert out == [500.0]


def test_fetch_elevations_failure_returns_none(monkeypatch):
    async def boom(self, url, params=None, headers=None):
        raise RuntimeError("offline")
    monkeypatch.setattr(gc.httpx.AsyncClient, "get", boom)
    assert asyncio.run(gc.fetch_elevations([(1.0, 2.0)])) is None
    assert asyncio.run(gc.fetch_elevations([])) is None  # 空列表直接 None
