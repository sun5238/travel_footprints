"""匿名在线地理编码（ADR §9 边界内）。

只走**无账号、不关联画像**的公开 OSM 服务——Nominatim 官方 + Photon（Komoot 镜像）。
**禁止**带 key/账号的商业地理编码（高德/腾讯/百度/Google），见 DESIGN.md §1/§9/§11。

设计：
- 并行调两个源（asyncio.gather + wait_for 超时 3s），合并去重、按相关性排序。
- 自定义 User-Agent（OSM 使用政策要求），信号量限速 1 req/s（Nominatim 政策硬限）。
- 不缓存、不落盘、不建本地 place——前端命中只把坐标填进 route_point，与 §11"在线只用一次"不完全
  一致（当前 MVP 用户已选只填坐标不建 place），但保证零账号关联外发。

未来 P3 补"PBF 内存地名索引"（§7 产物 3）做离线优先，本端点降级为兜底。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx

# OSM 使用政策要求显式 User-Agent，标识项目与负责人邮箱（占位：项目名 + 本地端口）。
# 生产部署应改成项目真名 + 联系方式；本机仅占位。
_USER_AGENT = "travel-footprints/0.1 (offline-first; contact: local)"

# Nominatim 政策硬限 1 req/s；两个源交替也只共享一个信号量避免风暴。
_MIN_INTERVAL_S = 1.0
_last_call_ts: dict[str, float] = {}
_rate_lock = asyncio.Lock()

DEFAULT_TIMEOUT_S = 3.0
MAX_RESULTS = 8

# 按源独立超时：Photon 实测响应 6~10s（慢但可用），给足预算避免把可用结果掐掉；
# Nominatim 官方源通常快，但连不上时会拖满整组预算——单独给短超时，死源快速失败。
NOMINATIM_TIMEOUT_S = 5.0
PHOTON_TIMEOUT_S = 15.0

NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
PHOTON_URL = "https://photon.komoot.io/api/"


async def _rate_limit(key: str) -> None:
    """按源限速：同源两次请求间隔 >= _MIN_INTERVAL_S。"""
    async with _rate_lock:
        last = _last_call_ts.get(key, 0.0)
        now = time.monotonic()
        wait = _MIN_INTERVAL_S - (now - last)
        if wait > 0:
            await asyncio.sleep(wait)
        _last_call_ts[key] = time.monotonic()


async def _query_nominatim(client: httpx.AsyncClient, q: str, city_hint: str | None) -> list[dict[str, Any]]:
    """Nominatim：精确 q 搜索（city_hint 仅当 q 不含城市前缀时附加，避免被 Nominatim 当区域限制误用）。"""
    params = {"q": q, "format": "jsonv2", "limit": str(MAX_RESULTS), "addressdetails": "0"}
    if city_hint and city_hint not in q:
        # Nominatim q 参数支持 "名称, 城市" 的自然逗号写法
        params["q"] = f"{q}, {city_hint}"
    await _rate_limit("nominatim")
    r = await client.get(NOMINATIM_URL, params=params, headers={"User-Agent": _USER_AGENT})
    r.raise_for_status()
    rows = r.json()
    out: list[dict[str, Any]] = []
    for row in rows:
        lat = row.get("lat")
        lon = row.get("lon")
        if lat is None or lon is None:
            continue
        out.append(
            {
                "name": row.get("display_name", "").split(",")[0].strip() or q,
                "display": row.get("display_name") or "",
                "lat": float(lat),
                "lng": float(lon),
                "source": "nominatim",
                "osm_id": str(row["osm_id"]) if row.get("osm_id") is not None else None,
                "osm_type": row.get("osm_type"),
                "class": row.get("class"),
            }
        )
    return out


async def _query_photon(client: httpx.AsyncClient, q: str, city_hint: str | None) -> list[dict[str, Any]]:
    """Photon：autocomplete 风格，含容错。city_hint 仅作用在 Nominatim（见上）；
    Photon 靠 q 中含城市前缀的"都江堰"自然写法消歧，不额外传参——空坐标参数会让它直接返回空。"""
    params = {"q": q, "limit": str(MAX_RESULTS)}
    await _rate_limit("photon")
    r = await client.get(PHOTON_URL, params=params, headers={"User-Agent": _USER_AGENT})
    r.raise_for_status()
    data = r.json()
    out: list[dict[str, Any]] = []
    for feat in data.get("features", []):
        coords = feat.get("geometry", {}).get("coordinates")
        if not coords or len(coords) < 2:
            continue
        props = feat.get("properties", {}) or {}
        name = props.get("name") or ""
        if not name:
            continue
        out.append(
            {
                "name": name,
                "display": _photon_display(props),
                "lat": float(coords[1]),
                "lng": float(coords[0]),
                "source": "photon",
                "osm_id": str(props.get("osm_id")) if props.get("osm_id") is not None else None,
                "osm_type": props.get("osm_type"),
                "class": props.get("osm_key"),
            }
        )
    return out


def _photon_display(props: dict[str, Any]) -> str:
    parts = [props.get("name"), props.get("street"), props.get("city"), props.get("state"), props.get("country")]
    return ", ".join(p for p in parts if p)


def _dedupe_merge(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """合并两源：按 (lat,lng) 6 位小数去重，Nominatim 优先；同坐标合并 source 列表。"""
    seen: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for r in results:
        key = f"{round(r['lat'], 6)},{round(r['lng'], 6)}"
        if key in seen:
            existing = seen[key]
            if r["source"] not in existing["sources"]:
                existing["sources"].append(r["source"])
            # 用更长的 display 名覆盖
            if len(r.get("display", "")) > len(existing.get("display", "")):
                existing["display"] = r["display"]
            continue
        r = {**r, "sources": [r["source"]]}
        seen[key] = r
        order.append(key)
    return [seen[k] for k in order]


async def geocode(query: str, city_hint: str | None = None) -> list[dict[str, Any]]:
    """并行查 Nominatim 与 Photon，合并去重排序。任一源失败/超时不影响另一源。

    Returns: [{name, display, lat, lng, source, sources[], osm_id?, osm_type?, class?}]
    """
    q = (query or "").strip()
    if not q:
        return []
    async with httpx.AsyncClient(timeout=PHOTON_TIMEOUT_S) as client:
        tasks = [
            asyncio.wait_for(_query_nominatim(client, q, city_hint), timeout=NOMINATIM_TIMEOUT_S),
            asyncio.wait_for(_query_photon(client, q, city_hint), timeout=PHOTON_TIMEOUT_S),
        ]
        # 任一源失败/超时 → 清掉该源，不影响另一源
        results_lists = await asyncio.gather(*tasks, return_exceptions=True)
    merged: list[dict[str, Any]] = []
    for res in results_lists:
        if isinstance(res, Exception):
            continue
        merged.extend(res)
    return _dedupe_merge(merged)[:MAX_RESULTS]


# IP-api.com 匿名无 key；返回城市 + 坐标。只取 city/region/country 与 lat/lon。
# 属 §9 允许的匿名外发（IP + 位置，无账号关联）。
IPAPI_URL = "http://ip-api.com/json/?fields=status,countryCode,city,regionName,lat,lon,query"

# 在线离散高程（匿名无 key、DESIGN §9 边界内）。主源 open-meteo（Cloudflare CDN，
# 国内实测 ~2s vs OpenTopoData ~7s），OpenTopoData 的 SRTM90m 全球集作兜底。
# 样例：https://api.open-meteo.com/v1/elevation?latitude=30.5,30.6&longitude=104.0,104.2
# 样例：https://api.opentopodata.org/v1/srtm90m?locations=30.5,104.0|30.6,104.2
OPEN_METEO_URL = "https://api.open-meteo.com/v1/elevation"
OPEN_TOPO_URL = "https://api.opentopodata.org/v1/srtm90m"
_ELE_CHUNK = 100  # 两源单次批量上限都是 100 点


async def _fetch_elevs_open_meteo(client: httpx.AsyncClient, points: list[tuple[float, float]]) -> list[float | None] | None:
    """open-meteo：latitude/longitude 逗号列表批量；任段失败 → None（整体回退）。"""
    out: list[float | None] = []
    for i in range(0, len(points), _ELE_CHUNK):
        chunk = points[i : i + _ELE_CHUNK]
        r = await client.get(
            OPEN_METEO_URL,
            params={
                "latitude": ",".join(f"{a:.5f}" for a, _ in chunk),
                "longitude": ",".join(f"{b:.5f}" for _, b in chunk),
            },
            headers={"User-Agent": _USER_AGENT},
        )
        r.raise_for_status()
        elevs = r.json().get("elevation")
        if not isinstance(elevs, list) or len(elevs) != len(chunk):
            raise ValueError("open-meteo 响应形状异常")  # 抛出 → 外层统一回退兜底源
        out.extend(float(e) if e is not None else None for e in elevs)
    return out


async def _fetch_elevs_open_topo(client: httpx.AsyncClient, points: list[tuple[float, float]]) -> list[float | None] | None:
    """OpenTopoData（SRTM90m）：locations 竖线分隔批量。"""
    out: list[float | None] = []
    for i in range(0, len(points), _ELE_CHUNK):
        chunk = points[i : i + _ELE_CHUNK]
        locations = "|".join(f"{a:.5f},{b:.5f}" for a, b in chunk)
        r = await client.get(OPEN_TOPO_URL, params={"locations": locations}, headers={"User-Agent": _USER_AGENT})
        r.raise_for_status()
        results = r.json().get("results")
        if not results or len(results) != len(chunk):
            return None
        out.extend(float(row.get("elevation")) if row.get("elevation") is not None else None for row in results)
    return out


async def fetch_elevations(points: list[tuple[float, float]]) -> list[float | None] | None:
    """批量查一组 (lat,lng) 的海拔（米）。匿名无 key。失败/不可达 → None。

    主源 open-meteo，失败回退 OpenTopoData。全部失败 → None。
    Returns: [ele_m] 与输入等长；单个缺失点用 None。
    """
    if not points:
        return None
    try:
        async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT_S) as client:
            try:
                return await _fetch_elevs_open_meteo(client, points)
            except Exception:
                return await _fetch_elevs_open_topo(client, points)
    except Exception:
        return None

REVERSE_URL = "https://nominatim.openstreetmap.org/reverse"


# 命名要素优先级：有门牌→road；否则 suburb/village/town/city；最后回退 display_name。
_REVERSE_NAME_KEYS = ("road", "pedestrian", "suburb", "neighbourhood", "quarter", "village", "town", "city")


async def reverse_geocode(lat: float, lng: float) -> dict[str, Any] | None:
    """逆地理编码：坐标 → 附近地名/邮政地址（匿名无 key，DESIGN §9 边界内）。

    用于地图选点后给途经点一个可读名（周围参照物优先，实在不行用邮政地址）。

    Returns: {name, display, address}
      - name：road/区域等最具辨识要素；无则从 display_name 截首段
      - display：完整地址（含邮编）
      - address：Nominatim 原始 address dict（含 road/postcode 等）
    """
    if lat is None or lng is None:
        return None
    try:
        async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT_S) as client:
            r = await client.get(
                REVERSE_URL,
                params={"lat": str(lat), "lon": str(lng), "format": "jsonv2", "addressdetails": "1"},
                headers={"User-Agent": _USER_AGENT},
            )
            r.raise_for_status()
        data = r.json()
        display = data.get("display_name") or ""
        addr = data.get("address") or {}
        # 精准优先：display 首段若是"有名字的具体要素"（小区/大厦/地标/POI，即不等于 road
        # 且非宽泛行政区词），直接用首段——比如"南桥"而不再只给 road"南街"。
        # 否则退 road+门牌 → road → 行政区名。
        road = addr.get("road") or addr.get("pedestrian") or addr.get("highway")
        house = addr.get("house_number")
        first = display.split(",")[0].strip() if display else ""
        admin = {addr.get(k) for k in ("city", "town", "village", "suburb", "county", "municipality")}
        # 首段 ≥2 字才是有效具名要素；过短（如门牌占位）退回 road+门牌。
        if first and len(first) >= 2 and first != road and first not in admin:
            name = first
        elif road:
            name = f"{road} {house}".strip() if house else road
        else:
            name = first or None
        return {"name": name, "display": display, "address": addr}
    except Exception:
        return None


async def ip_geo() -> dict[str, Any] | None:
    """按出口 IP 定位城市（匿名无 key）。失败/超时返回 None。

    Returns: {city, region, country, lat, lng, ip}
    """
    try:
        async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT_S) as client:
            r = await client.get(IPAPI_URL, headers={"User-Agent": _USER_AGENT})
            r.raise_for_status()
        data = r.json()
        if data.get("status") != "success":
            return None
        return {
            "city": data.get("city"),
            "region": data.get("regionName"),
            "country": data.get("countryCode"),
            "lat": data.get("lat"),
            "lng": data.get("lon"),
            "ip": data.get("query"),
        }
    except Exception:
        return None
