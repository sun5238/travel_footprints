"""用本地 DEM 缓存沿路线算坡度/海拔剖面——路书路线"按坡度着色"与"海拔曲线 + 爬坡单元"共用。

DEM 来源：``<data_root>/tmp/dem_cache/<z>/<x>/<y>.png``（terrarium 编码瓦片）——**与
``/api/dem`` 惰性代理共用同一份 LRU 缓存**（ADR-0009：无构建期，单源）。采样只读本地缓存、
**绝不联网**；缓存里没有就返回 None（保存快照据此判"无高程"，不落库、不出网）。

- ``sample(lat, lng, dem_root, zooms)``：最近邻取像素高程(m)（带瓦片缓存）。
- ``sample_avg(lat, lng, dem_root, zooms, half)``：中心周围 (2half+1)² 像素平均 → 抗单像素噪声。
- ``route_grades(segments, dem_root, step_m)``：把路线按 step_m 等距细分，逐小段算坡度(%)。
- ``route_profile(coords, dem_root, step_m)``：沿路线等距重采样 → 剖面 [{d_km, ele}]。
- ``box_smooth`` / ``detect_climbs``：纯函数——剖面平滑 + 连续上升段（谷→峰）检测爬坡单元。

缓存只存 z8-11（见 ``dem.DEM_MIN_ZOOM/DEM_MAX_ZOOM``）；采样从 z11 起逐档回退到 z8，
哪一档的瓦片在本地就用哪一档（走廊预取通常把 z11 也灌进来，故多为 z11）。
"""

from __future__ import annotations

import math
import threading
from collections import OrderedDict
from pathlib import Path

# 采样 zoom：高→低逐档回退。与 dem.DEM_MIN_ZOOM/DEM_MAX_ZOOM(8..11) 对应；不 import dem
# 以保持本模块纯 PIL、零运行时依赖（.pylibs 无 numpy）。
DEM_SAMPLE_ZOOMS = (11, 10, 9, 8)

# 解码后的瓦片图缓存（有界 LRU）。256×256 RGB ≈ 200KB/张；一条 100km 路线要读上千张，
# 无界会随请求累积到 GB 级，故封顶并淘汰最久未用的（sync 端点跑线程池，加锁防并发改字典）。
_TILE_CACHE: "OrderedDict[tuple, object]" = OrderedDict()
_TILE_CACHE_MAX = 256
_TILE_CACHE_LOCK = threading.Lock()


def _tile_image(dem_root: Path, z: int, x: int, y: int):
    """读 terrarium PNG 为 PIL Image（纯 PIL，不用 numpy）。**只缓存命中**——缓存瓦片
    会随时间被在线代理补进来，缓存 miss 会失效，故 miss 不落缓存（下次重试即可）。"""
    key = (str(dem_root), z, x, y)
    with _TILE_CACHE_LOCK:
        img = _TILE_CACHE.get(key)
        if img is not None:
            _TILE_CACHE.move_to_end(key)  # LRU：命中挪到末尾
            return img
    png = dem_root / str(z) / str(x) / f"{y}.png"
    if not png.exists():
        return None
    try:
        import io

        from PIL import Image

        img = Image.open(io.BytesIO(png.read_bytes())).convert("RGB")
        img.load()
    except Exception:
        return None
    with _TILE_CACHE_LOCK:
        _TILE_CACHE[key] = img
        while len(_TILE_CACHE) > _TILE_CACHE_MAX:
            _TILE_CACHE.popitem(last=False)  # 淘汰最久未用
    return img


def _pixel(lat: float, lng: float, z: int) -> tuple[int, int, float, float]:
    """返回 (x, y, col, row)：瓦片号 + 瓦片内像素坐标（0..256）。"""
    n = 1 << z
    xf = (lng + 180.0) / 360.0 * n
    lat_r = math.radians(lat)
    merc = math.log(math.tan(lat_r) + 1.0 / math.cos(lat_r)) / math.pi
    yf = (1.0 - merc) / 2.0 * n
    x, y = int(math.floor(xf)), int(math.floor(yf))
    return x, y, (xf - x) * 256.0, (yf - y) * 256.0


def _decode(r: int, g: int, b: int) -> float:
    """terrarium 像素解码为高程(m)：(R*256 + G + B/256) - 32768。"""
    return float(r * 256 + g + b / 256.0 - 32768.0)


def sample(lat: float, lng: float, dem_root: Path, zooms: tuple[int, ...] = DEM_SAMPLE_ZOOMS) -> float | None:
    """最近邻采样该点高程(m)。terrarium 解码：(R*256 + G + B/256) - 32768。

    逐档回退：从 zooms 里最高档起，哪档本地有瓦片就用哪档；全无 → None（不联网）。
    """
    for z in zooms:
        x, y, col, row = _pixel(lat, lng, z)
        img = _tile_image(dem_root, z, x, y)
        if img is None:
            continue
        try:
            r, g, b = img.getpixel((min(255, int(col)), min(255, int(row))))
            return _decode(r, g, b)
        except Exception:
            continue
    return None


def sample_avg(
    lat: float, lng: float, dem_root: Path, zooms: tuple[int, ...] = DEM_SAMPLE_ZOOMS, half: int = 2
) -> float | None:
    """中心像素周围 (2*half+1)² 有效像素平均高程(m)——抗单像素噪声。

    逐档回退（见 ``sample``）。z11 在成都纬度约 66m/px，half=2 → 约 330m 窗（远小于
    256px 瓦片，跨瓦片边界忽略；下游还有 ~500m 箱型平滑）。无瓦片/无有效像素 → None。
    """
    for z in zooms:
        x, y, col, row = _pixel(lat, lng, z)
        img = _tile_image(dem_root, z, x, y)
        if img is None:
            continue
        c0, r0 = int(col), int(row)
        vals: list[float] = []
        for dr in range(-half, half + 1):
            for dc in range(-half, half + 1):
                cc = min(255, max(0, c0 + dc))
                rr = min(255, max(0, r0 + dr))
                try:
                    r, g, b = img.getpixel((cc, rr))
                    vals.append(_decode(r, g, b))
                except Exception:
                    continue
        if vals:
            return sum(vals) / len(vals)
    return None


def _haversine_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a))) * 1000.0


def route_grades(segments, dem_root: Path, step_m: float = 120.0) -> list[dict]:
    """路线 [[ [lng,lat], ... ], ...] → 细分小段 [{coords:[[lng,lat],[lng,lat]], grade:%}]。

    grade = Δh/Δ平距×100（上升为正）；任一端无高程 → 该小段 grade=None（前端按灰处理）。
    """
    out: list[dict] = []
    for seg in segments:
        if len(seg) < 2:
            continue
        for a, b in zip(seg[:-1], seg[1:]):
            (lng1, lat1), (lng2, lat2) = a, b
            dist = _haversine_m(lat1, lng1, lat2, lng2)
            n = max(1, int(dist // step_m) if step_m > 0 else 1)
            for i in range(n):
                t0, t1 = i / n, (i + 1) / n
                p0 = (lng1 + (lng2 - lng1) * t0, lat1 + (lat2 - lat1) * t0)
                p1 = (lng1 + (lng2 - lng1) * t1, lat1 + (lat2 - lat1) * t1)
                e0 = sample(p0[1], p0[0], dem_root)
                e1 = sample(p1[1], p1[0], dem_root)
                d = _haversine_m(p0[1], p0[0], p1[1], p1[0])
                grade = None
                if e0 is not None and e1 is not None and d > 0.5:
                    grade = round((e1 - e0) / d * 100.0, 2)
                out.append({"coords": [list(p0), list(p1)], "grade": grade})
    return out


# 剖面重采样点数上限：过长路线按比例放大间距，避免 DEM 采样点数爆炸（~6000 点足够画曲线）。
_MAX_PROFILE_PTS = 6000


def _resample_points(coords: list[list[float]], step_m: float) -> list[tuple[float, float, float]]:
    """沿折线（[[lng,lat],...]）等距重采样 → [(lat, lng, d_m)]，含首尾。"""
    pts = [(c[1], c[0]) for c in coords]  # (lat,lng)
    cum = [0.0]
    for i in range(1, len(pts)):
        cum.append(cum[-1] + _haversine_m(pts[i - 1][0], pts[i - 1][1], pts[i][0], pts[i][1]))
    total = cum[-1]
    if total <= 0:
        return [(pts[0][0], pts[0][1], 0.0)]
    step_m = max(step_m, total / _MAX_PROFILE_PTS)
    out: list[tuple[float, float, float]] = []
    j = 0
    d = 0.0
    while d <= total + 1e-6:
        while j < len(pts) - 2 and cum[j + 1] < d:
            j += 1
        seg = cum[j + 1] - cum[j]
        t = 0.0 if seg <= 0 else (d - cum[j]) / seg
        la = pts[j][0] + (pts[j + 1][0] - pts[j][0]) * t
        lng = pts[j][1] + (pts[j + 1][1] - pts[j][1]) * t
        out.append((la, lng, d))
        d += step_m
    if out[-1][2] < total - 1e-6:
        out.append((pts[-1][0], pts[-1][1], total))
    return out


def route_profile(coords: list[list[float]], dem_root: Path, step_m: float = 100.0) -> list[dict]:
    """沿路线（[[lng,lat],...]）等距重采样 ~step_m → 剖面 [{"d_km", "ele"}]（ele=m 或 None）。"""
    out: list[dict] = []
    for la, lng, d in _resample_points(coords, step_m):
        out.append({"d_km": round(d / 1000.0, 3), "ele": sample_avg(la, lng, dem_root)})
    return out


def box_smooth(vals: list[float | None], win: int) -> list[float | None]:
    """一维箱型平滑（win 为点数，奇数）。None 跳过；中心落点窗口内全 None → None。"""
    n = len(vals)
    if win <= 1 or n == 0:
        return list(vals)
    h = win // 2
    out: list[float | None] = []
    for i in range(n):
        lo, hi = max(0, i - h), min(n, i + h + 1)
        window = [v for v in vals[lo:hi] if v is not None]
        out.append(sum(window) / len(window) if window else None)
    return out


def detect_climbs(
    d_km: list[float],
    ele: list[float | None],
    ele_fine: list[float | None] | None = None,
    ascent_min_m: float = 30.0,
    len_min_km: float = 0.5,
    merge_drop_m: float = 10.0,
) -> list[dict]:
    """从等距剖面检测"爬坡单元"=连续上升段（谷底→峰顶）。

    分段规则：沿平滑剖面找局部极值，谷→峰为一段上升；中间落差 < merge_drop_m 的小起伏
    并入同一座坡（不切断）。长度 < len_min_km 或净爬升 < ascent_min_m 的不算单元。
    - ele：平滑剖面（定边界 + 平均坡度）；
    - ele_fine：较细剖面（同长度，用于单元内"最大坡度"复核），缺省用 ele。

    Returns: [{"d0_km","d1_km","len_km","asc_m","avg_grade_pct","max_grade_pct","level"}]。
    """
    n = len(d_km)
    if n < 3 or len(ele) != n:
        return []
    if any(e is None for e in ele):
        return []
    fine = ele if ele_fine is None else ele_fine

    # 局部极值下标（含首尾）
    tps = [0]
    for i in range(1, n - 1):
        if (ele[i] - ele[i - 1]) * (ele[i + 1] - ele[i]) < 0:
            tps.append(i)
    if tps[-1] != n - 1:
        tps.append(n - 1)

    def emit(i0: int, i1: int) -> dict | None:
        if i1 <= i0:
            return None
        length = d_km[i1] - d_km[i0]
        if length < len_min_km:
            return None
        asc = sum(max(0.0, ele[j] - ele[j - 1]) for j in range(i0 + 1, i1 + 1))
        if asc < ascent_min_m:
            return None
        max_grade = 0.0
        for j in range(i0 + 1, i1 + 1):
            dd = (d_km[j] - d_km[j - 1]) * 10.0  # km→ 每 0.01km 的比例（%(grade)=Δh/dd）
            if dd > 0 and fine[j] is not None and fine[j - 1] is not None:
                g = (fine[j] - fine[j - 1]) / dd
                max_grade = max(max_grade, g)
        avg = asc / (length * 10.0) if length > 0 else 0.0
        score = length * avg
        level = "轻松" if score < 4 else ("中等" if score < 10 else ("较难" if score < 20 else "困难"))
        return {
            "d0_km": round(d_km[i0], 2),
            "d1_km": round(d_km[i1], 2),
            "len_km": round(length, 2),
            "asc_m": round(asc, 0),
            "avg_grade_pct": round(avg, 1),
            "max_grade_pct": round(max_grade, 1),
            "level": level,
        }

    climbs: list[dict] = []
    start: int | None = None
    peak: int | None = None
    for k in range(len(tps) - 1):
        a, b = tps[k], tps[k + 1]
        if ele[b] > ele[a]:  # 上升
            if start is None:
                start = a
            peak = b
        elif start is not None:  # 下降
            drop = ele[peak] - ele[b] if peak is not None else 0.0
            if drop >= merge_drop_m:
                c = emit(start, peak)
                if c:
                    climbs.append(c)
                start, peak = None, None
            # 小起伏：不切断，继续同一座坡
    if start is not None and peak is not None:
        c = emit(start, peak)
        if c:
            climbs.append(c)
    return climbs