"""DEM 惰性代理：有界 LRU 磁盘缓存 → 在线 AWS Terrarium（**唯一数据源，无构建期**）。

背景（见 DESIGN §7.5/§11、ADR-0009）：3D 地形要全球可用，但全量离线省份 DEM 太贵
（四川 30m 原始 ≈5.7GB）。故改为**惰性代理**：在线时看哪儿取哪儿，看过的自动落盘；
磁盘缓存按 mtime 做 LRU、封顶 ``DEM_CACHE_MAX_BYTES``（默认 512MB），不随浏览无限增长。
坡面/坡度采样（``slope.py``）读**同一份** ``dem_cache``——单源，不再有构建期 raw 层。

解析顺序（``resolve_tile``）：
  ① ``<root>/tmp/dem_cache/{z}/{x}/{y}.png``    持久 LRU 缓存（跨重启有效）
  ② 在线拉 terrarium → 校验 PNG → 原子写① → 回
  ③ 失败/离线 → None（路由据 ``DEM_FLAT_FALLBACK`` 决定回平地占位 PNG 还是 204）

运行时**只依赖 stdlib + httpx/curl + PIL**：不 import pmtiles/numpy（``run.sh`` 的
PYTHONPATH 指向另一个空 .pylibs，pmtiles 仅在 .pylibs 里、不可靠）。下载用 curl 子进程
（terrain.py 经验：该 host 对 httpx 不稳、curl 稳），返回未放大 raw（放大交给前端
``terrain.exaggeration`` 运行期做）。
"""

from __future__ import annotations

import os
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .terrain import TERRAIN_URL_TMPL, _PNG_MAGIC, count_tiles, tile_range

# ---- 常量 ----
DEM_MIN_ZOOM = 8   # 前端 source 的 zoom 区间（~90m，省流量）
DEM_MAX_ZOOM = 11  # z11 @四川 ≈66m/px；再往里由 MapLibre overzoom，不取新数据
DEM_UPSTREAM_MAX_ZOOM = 15  # AWS Terrarium 原生上限（z0-15）
DEM_CAP_ENV = "DEM_CACHE_MAX_BYTES"
DEM_CAP_DEFAULT = 512 << 20  # 512 MB
DEM_PREFETCH_MAX_TILES_ENV = "DEM_PREFETCH_MAX_TILES"
DEM_PREFETCH_MAX_TILES = 1500  # 一次预取的瓦片预算（超出从最高 zoom 砍）
DEM_PREFETCH_WORKERS_ENV = "DEM_PREFETCH_WORKERS"
DEM_PREFETCH_WORKERS = 12  # 并发线程数：跨太平洋单 TCP 连接被掐（~2-4KB/s），实测 12 并发聚合 ~10 倍
DEM_CAP_MIN_INTERVAL = 15.0  # 两次上限扫描的最小间隔（秒）
_DEM_FETCH_TIMEOUT_S = 20
_DEM_CONNECT_TIMEOUT_S = 8  # 先于总超时掐死连不上的情况，快速重试/回退


def cache_dir(root: Path) -> Path:
    return Path(root) / "tmp" / "dem_cache"


def _cache_path(root: Path, z: int, x: int, y: int) -> Path:
    return cache_dir(root) / str(z) / str(x) / f"{y}.png"


def _valid_png(blob: bytes) -> bool:
    return len(blob) > 300 and blob[:8] == _PNG_MAGIC


def _read_valid(p: Path) -> bytes | None:
    """读文件并校验；坏/截断 → 删掉返回 None（避免服务残缺瓦片）。"""
    try:
        blob = p.read_bytes()
    except OSError:
        return None
    if _valid_png(blob):
        return blob
    try:
        p.unlink()
    except OSError:
        pass
    return None


def read_local(root: Path, z: int, x: int, y: int) -> bytes | None:
    """读本地 LRU 缓存；命中刷新 mtime（LRU = 最近被服务，而非下载时刻）。不联网。"""
    c = _cache_path(root, z, x, y)
    if c.exists():
        b = _read_valid(c)
        if b is not None:
            try:
                os.utime(c, None)
            except OSError:
                pass
            return b
    return None


def fetch_online(z: int, x: int, y: int) -> bytes | None:
    """在线拉一张 terrarium PNG（curl 子进程，稳）；失败/非 PNG → None。"""
    url = TERRAIN_URL_TMPL.format(z=z, x=x, y=y)
    r = subprocess.run(
        ["curl", "-sS", "--fail", "--retry", "2", "--retry-delay", "1",
         "--connect-timeout", str(_DEM_CONNECT_TIMEOUT_S),
         "--max-time", str(_DEM_FETCH_TIMEOUT_S), url],
        capture_output=True,
    )
    if r.returncode != 0:
        return None
    blob = r.stdout
    return blob if _valid_png(blob) else None


_REPLACE_LOCK = threading.Lock()


def store_cached(root: Path, z: int, x: int, y: int, blob: bytes) -> Path:
    """原子落盘：写 ``*.tmp.<pid>.<tid>`` → ``os.replace``；随后节流跑一次上限驱逐。"""
    p = _cache_path(root, z, x, y)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{p.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    tmp.write_bytes(blob)
    os.replace(tmp, p)
    maybe_enforce_cap(root)
    return p


# ---- 单飞（sync 路由跑线程池，防同一瓦片并发重复下载） ----
_INFLIGHT: dict[tuple[int, int, int], threading.Event] = {}
_INFLIGHT_LOCK = threading.Lock()


def resolve_tile(root: Path, z: int, x: int, y: int) -> bytes | None:
    """① raw → ② 缓存 → ③ 在线(单飞)+落盘 → ④ None。"""
    b = read_local(root, z, x, y)
    if b is not None:
        return b
    key = (z, x, y)
    with _INFLIGHT_LOCK:
        ev = _INFLIGHT.get(key)
        if ev is None:
            ev = threading.Event()
            _INFLIGHT[key] = ev
            owner = True
        else:
            owner = False
    if not owner:
        ev.wait(_DEM_FETCH_TIMEOUT_S + 5)
        return read_local(root, z, x, y)
    try:
        blob = fetch_online(z, x, y)
        if blob:
            store_cached(root, z, x, y, blob)
        return blob
    finally:
        with _INFLIGHT_LOCK:
            _INFLIGHT.pop(key, None)
        ev.set()


# ---- 有界 LRU 驱逐（按文件 mtime；持久缓存 → 跨重启有效） ----
_CAP_LOCK = threading.Lock()
_LAST_CAP_CHECK = 0.0


def enforce_dem_cap(root: Path, max_bytes: int | None = None) -> int:
    """缓存超上限 → 按 mtime（最久未被服务）先删，返回被删字节数。"""
    if max_bytes is None:
        max_bytes = int(os.environ.get(DEM_CAP_ENV, DEM_CAP_DEFAULT))
    d = cache_dir(root)
    if not d.exists():
        return 0
    files: list[tuple[Path, int, float]] = []
    for p in d.glob("*/*/*.png"):
        try:
            st = p.stat()
        except OSError:
            continue
        files.append((p, st.st_size, st.st_mtime))
    total = sum(s for _, s, _ in files)
    if total <= max_bytes:
        return 0
    files.sort(key=lambda t: t[2])  # 最久未服务在前
    evicted = 0
    for p, s, _ in files:
        if total <= max_bytes:
            break
        try:
            p.unlink()
        except OSError:
            continue
        total -= s
        evicted += s
    return evicted


def maybe_enforce_cap(root: Path) -> None:
    """节流版 enforce_dem_cap：避免每片都全目录 scan。"""
    global _LAST_CAP_CHECK
    now = time.monotonic()
    with _CAP_LOCK:
        if now - _LAST_CAP_CHECK < DEM_CAP_MIN_INTERVAL:
            return
        _LAST_CAP_CHECK = now
    enforce_dem_cap(root)


# ---- 平地占位瓦片（离线兜底，避免 MapLibre raster-dem 对空 204 逐片报错） ----
_FLAT_PNG: bytes | None = None
_FLAT_LOCK = threading.Lock()


def flat_tile_png() -> bytes:
    """256×256 terrarium 0m 平地 PNG（v=32768 → RGB(128,0,0)）。"""
    global _FLAT_PNG
    if _FLAT_PNG is None:
        with _FLAT_LOCK:
            if _FLAT_PNG is None:
                import io

                from PIL import Image

                img = Image.new("RGB", (256, 256), (128, 0, 0))
                buf = io.BytesIO()
                img.save(buf, "PNG")
                _FLAT_PNG = buf.getvalue()
    return _FLAT_PNG


def flat_fallback_enabled() -> bool:
    return os.environ.get("DEM_FLAT_FALLBACK", "1") not in ("0", "false", "False")


# ---- 预取（后台） ----
def prefetch_zooms(bbox: tuple[float, float, float, float], minzoom: int, maxzoom: int,
                   budget: int | None = None) -> tuple[int, int, int]:
    """算预取的 zoom 上界：从 maxzoom 往下砍到总瓦片数 ≤ budget；返回 (minzoom, z1, 总数)。"""
    if budget is None:
        budget = int(os.environ.get(DEM_PREFETCH_MAX_TILES_ENV, DEM_PREFETCH_MAX_TILES))
    z1 = maxzoom
    while z1 > minzoom and count_tiles(bbox, minzoom, z1) > budget:
        z1 -= 1
    return minzoom, z1, count_tiles(bbox, minzoom, z1)


def prefetch(root: Path, bbox: tuple[float, float, float, float], minzoom: int,
             maxzoom: int, progress=None) -> dict[str, int]:
    """按 bbox 预取（线程池并发逐片走 resolve_tile，共用缓存/单飞）。

    并发收益来自链路：跨太平洋方向单 TCP 连接被掐在 ~2-4KB/s（每次还要付
    6~21s TLS 握手），实测 12 并发聚合吞吐 ~10 倍。resolve_tile 单飞保证同
    瓦片不会重复下载，线程池只是把不同瓦片的握手/传输摊开。
    返回 {minzoom,maxzoom,tiles,fetched}。
    """
    s, w, n, e = bbox
    lo, hi, total = prefetch_zooms(bbox, minzoom, maxzoom)
    workers = max(1, int(os.environ.get(DEM_PREFETCH_WORKERS_ENV, DEM_PREFETCH_WORKERS)))
    done = 0
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for z in range(lo, hi + 1):
            x0, x1, y0, y1 = tile_range(s, w, n, e, z)
            coords = [(z, x, y) for x in range(x0, x1 + 1) for y in range(y0, y1 + 1)]
            # ex.map 保序串流，边完成边计进度 + 落缓存
            for _ in ex.map(lambda c: resolve_tile(root, *c), coords):
                done += 1
                if progress and done % 50 == 0:
                    progress(done, total)
            # 每层扫一次上限，防大预取冲过头
            enforce_dem_cap(root)
    enforce_dem_cap(root)
    return {"minzoom": lo, "maxzoom": hi, "tiles": total, "fetched": done}


def count_prefetch(bbox: tuple[float, float, float, float], minzoom: int, maxzoom: int) -> int:
    """只算预取会碰的瓦片数（不 IO），供路由返回/预算判断。"""
    return prefetch_zooms(bbox, minzoom, maxzoom)[2]


__all__ = [
    "DEM_UPSTREAM_MAX_ZOOM",
    "DEM_MIN_ZOOM",
    "DEM_MAX_ZOOM",
    "cache_dir",
    "resolve_tile",
    "read_local",
    "fetch_online",
    "store_cached",
    "enforce_dem_cap",
    "maybe_enforce_cap",
    "flat_tile_png",
    "flat_fallback_enabled",
    "prefetch",
    "prefetch_zooms",
    "count_prefetch",
]