"""3D 地形 DEM 打包：AWS Terrain Tiles (terrarium) → terrain.pmtiles（离线 3D 地图）。

数据源：AWS Terrain Tiles ``https://elevation-tiles-prod.s3.amazonaws.com/terrarium/{z}/{x}/{y}.png``
（免费匿名，z0-15，terrarium 编码的 256px DEM PNG——正是 MapLibre ``raster-dem`` +
``encoding:"terrarium"`` 的标准输入）。

流程：按 bbox 下载 z[min..max] 的 terrarium PNG → ``pmtiles-convert``（pip ``pmtiles`` 附带的
构建时 CLI）打成 ``<数据根>/tiles/terrain.pmtiles``。后端 `/tiles` 静态挂 + 前端 pmtiles 协议
已就绪（region.pmtiles 同一入口），零后端改动；浏览器端按范围请求取瓦片即能上地形。

边界 §9：Terrain Tiles 是"用户主动下载的区域栅格"，落数据根 ``tmp/terrain_zxy/``（原始瓦片）
与 ``tiles/terrain.pmtiles``（派生包，重建贵→落盘），与 Overpass/WorldCover 同语义。
纯函数 ``tile_range``（Web-Mercator 切块）可测试；下载/打包为构建时行为（模块顶层不 import
httpx，运行时不加载）。
"""

from __future__ import annotations

import argparse
import json
import math
import subprocess
from pathlib import Path

from .config import resolve_data_root
from .routing import load_pack

# 数据源与默认范围（成都走廊 bbox 由路网包节点推断，见 main）
TERRAIN_URL_TMPL = "https://elevation-tiles-prod.s3.amazonaws.com/terrarium/{z}/{x}/{y}.png"
DEFAULT_MIN_ZOOM = 10
DEFAULT_MAX_ZOOM = 13
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _lng2x(lng: float, z: int) -> int:
    n = 1 << z
    return int(math.floor((lng + 180.0) / 360.0 * n))


def _lat2y(lat: float, z: int) -> int:
    """Web-Mercator y 瓦片号（tan 溢出在 ±85°，走廊纬度内安全）。"""
    n = 1 << z
    lat_r = math.radians(lat)
    merc = math.log(math.tan(lat_r) + 1.0 / math.cos(lat_r)) / math.pi
    return int(math.floor((1.0 - merc) / 2.0 * n))


def tile_range(south: float, west: float, north: float, east: float, z: int) -> tuple[int, int, int, int]:
    """bbox(s,w,n,e) 在某 zoom 覆盖的瓦片范围 (x0, x1, y0, y1)，两端闭合。"""
    x0 = _lng2x(west, z)
    x1 = _lng2x(east, z)
    y0 = _lat2y(north, z)
    y1 = _lat2y(south, z)
    return min(x0, x1), max(x0, x1), min(y0, y1), max(y0, y1)


def _fetch(url: str, out: Path) -> bool:
    """下载一个瓦片：curl 直下（该 host 对 httpx/GDAL 不稳、curl 稳），带 curl 内建重试。"""
    if out.exists() and out.stat().st_size > 0:
        return True
    out.parent.mkdir(parents=True, exist_ok=True)
    r = subprocess.run(
        ["curl", "-sS", "--fail", "--retry", "3", "--retry-delay", "1", "--max-time", "40",
         "-o", str(out), url],
        capture_output=True,
    )
    if r.returncode == 0 and out.exists() and out.stat().st_size > 300 and out.read_bytes()[:8] == _PNG_MAGIC:
        return True
    out.unlink(missing_ok=True)
    return False


def download_terrain(
    bbox: tuple[float, float, float, float],
    tmp_dir: Path,
    min_zoom: int = DEFAULT_MIN_ZOOM,
    max_zoom: int = DEFAULT_MAX_ZOOM,
) -> tuple[int, int, list[tuple[int, int, int]]]:
    """下载 bbox 覆盖的 terrarium PNG 到 tmp_dir/{z}/{x}/{y}.png；返回 (总数, 成功数, 失败表)。"""
    south, west, north, east = bbox
    todo: list[tuple[int, int, int, str]] = []
    for z in range(min_zoom, max_zoom + 1):
        x0, x1, y0, y1 = tile_range(south, west, north, east, z)
        for x in range(x0, x1 + 1):
            for y in range(y0, y1 + 1):
                todo.append((z, x, y, TERRAIN_URL_TMPL.format(z=z, x=x, y=y)))
    ok, missing = 0, []
    for i, (z, x, y, url) in enumerate(todo):
        out = tmp_dir / f"{z}/{x}/{y}.png"
        if _fetch(url, out):
            ok += 1
        else:
            missing.append((z, x, y))
        if (i + 1) % 200 == 0:
            print(f"  ... {i + 1}/{len(todo)} 瓦片，成功 {ok}")
    print(f"    瓦片下载完成：{ok}/{len(todo)}")
    return len(todo), ok, missing


def build_pmtiles(tile_dir: Path, out_path: Path, min_zoom: int, max_zoom: int) -> Path:
    """把 z/x/y 目录打成 pmtiles（调用 `pmtiles.convert.disk_to_pmtiles` 库函数）。

    pip --target 不装 console script（无 pmtiles-convert bin），直接复用库里的打包函数。
    """
    tile_dir.mkdir(parents=True, exist_ok=True)
    meta = {"format": "png", "minzoom": min_zoom}
    (tile_dir / "metadata.json").write_text(json.dumps(meta), encoding="utf-8")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        from pmtiles.convert import disk_to_pmtiles
    except ImportError as exc:
        raise ValueError(
            "打包 terrain.pmtiles 需要构建时依赖 pmtiles（requirements-build.txt）。"
            "先装：cd backend && python3.12 -m pip install --target .pylibs -r requirements-build.txt"
        ) from exc
    print(f"==> disk_to_pmtiles → {out_path}")
    disk_to_pmtiles(
        str(tile_dir), str(out_path), maxzoom=max_zoom, scheme="zxy", tile_format="png", verbose=True
    )
    if not out_path.exists() or out_path.stat().st_size == 0:
        raise ValueError(f"打包产出无效: {out_path}")
    return out_path


def count_tiles(bbox: tuple[float, float, float, float], min_zoom: int, max_zoom: int) -> int:
    """bbox 在某 zoom 区间应覆盖的瓦片总数（完整性判断用）。"""
    total = 0
    for z in range(min_zoom, max_zoom + 1):
        x0, x1, y0, y1 = tile_range(bbox[0], bbox[1], bbox[2], bbox[3], z)
        total += (x1 - x0 + 1) * (y1 - y0 + 1)
    return total


def median_elevation(src: Path, sample: int = 4000) -> float:
    """抽样估计 DEM 中位高程（"相对高度"放大的参考基准）。"""
    import numpy as np
    from PIL import Image

    vals = []
    for png in list(src.glob("*/*/*.png"))[:6]:
        a = np.asarray(Image.open(png).convert("RGB")).astype(np.float32)
        e = a[..., 0] * 256.0 + a[..., 1] + a[..., 2] / 256.0 - 32768.0
        vals.append(e.ravel()[:: max(1, e.size // sample)])
    return float(np.median(np.concatenate(vals))) if vals else 0.0


def _blur_axis(a, r: int, axis: int):
    """沿 axis 做边长 2r+1 的盒式滑动平均（edge padding）。"""
    import numpy as np

    if r <= 0:
        return a
    k = 2 * r + 1
    pad = [(0, 0), (0, 0)]
    pad[axis] = (r, r)
    ap = np.pad(a, pad, mode="edge")
    c = np.cumsum(ap, axis=axis, dtype=np.float64)
    zshape = list(c.shape)
    zshape[axis] = 1
    c = np.concatenate([np.zeros(zshape), c], axis=axis)
    n = a.shape[axis]
    hi = np.take(c, np.arange(k, k + n), axis=axis)
    lo = np.take(c, np.arange(0, n), axis=axis)
    return ((hi - lo) / k).astype(a.dtype)


def smooth_elevation(e, radius: float, passes: int = 2):
    """对高程网格做低通（多趟盒式≈高斯），抹掉 DEM 像素级噪声、保留大山体走势。"""
    r = int(round(radius))
    if r <= 0:
        return e
    for _ in range(max(1, passes)):
        e = _blur_axis(_blur_axis(e, r, 1), r, 0)
    return e


def amplify_dir(src: Path, dst: Path, k: float, ref: float, smooth_px: float = 2.0) -> int:
    """DEM：先低通平滑（压噪声）→ 再按"相对高度"放大 e'=ref+(e-ref)*k，写 dst。

    放大让山影对低起伏地形更明显（MapLibre hillshade-exaggeration 上限为 1，只能预处理 DEM）；
    但直接放大会把网格噪声一起放大成"坑坑洼洼"，故先平滑。
    """
    import numpy as np
    from PIL import Image

    n = 0
    for png in src.glob("*/*/*.png"):
        out = dst / png.relative_to(src)
        if out.exists():
            n += 1
            continue
        a = np.asarray(Image.open(png).convert("RGB")).astype(np.float32)
        e = a[..., 0] * 256.0 + a[..., 1] + a[..., 2] / 256.0 - 32768.0
        e = smooth_elevation(e, smooth_px)
        # 取整到整米：抹掉亚米级小数（terrarium 的 B 通道），PNG 压缩率大升（否则平滑后体积翻几倍）
        v = np.round(np.clip(ref + (e - ref) * k, -32768.0, 32767.0)) + 32768.0
        r = np.floor(v / 256.0)
        g = np.floor(v - r * 256.0)
        b = np.floor((v - r * 256.0 - g) * 256.0)
        rgb = np.stack([r, g, b], axis=-1).astype(np.uint8)
        out.parent.mkdir(parents=True, exist_ok=True)
        Image.fromarray(rgb, "RGB").save(out, optimize=True)
        n += 1
    return n


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="AWS Terrain Tiles → terrain.pmtiles（离线 3D 地形）")
    ap.add_argument("--data-root", default=None, help="数据根（默认 TRAVEL_DATA_ROOT 或 ./travel_data）")
    ap.add_argument("--region", default="chengdu", help="规划区域 id（推断 bbox，默认）")
    ap.add_argument("--bbox", default=None, help="形如 s,w,n,e，覆盖 --region")
    ap.add_argument("--min-zoom", type=int, default=DEFAULT_MIN_ZOOM)
    ap.add_argument("--max-zoom", type=int, default=DEFAULT_MAX_ZOOM)
    ap.add_argument("--out", default=None, help="输出 pmtiles（默认 <root>/tiles/terrain.pmtiles）")
    ap.add_argument("--download", action="store_true", help="瓦片缺失时自动下载")
    ap.add_argument("--exaggerate", type=float, default=4.0, help="相对高度放大倍数（>1 让山影更明显；1=原始 DEM）")
    ap.add_argument("--ref", type=float, default=None, help="放大参考基准高程（默认取 DEM 中位）")
    ap.add_argument("--smooth", type=float, default=1.5, help="放大前的高程低通半径(px)，抹 DEM 噪声")
    args = ap.parse_args(argv)

    root = resolve_data_root(args.data_root)
    if args.bbox:
        south, west, north, east = (float(v) for v in args.bbox.split(","))
    else:
        pack = root / "regions" / args.region / "pack.json"
        if not pack.exists():
            pack = root / "routing" / "pack.json"
        if not pack.exists():
            raise ValueError(f"路网包不存在: {pack}（用 --bbox 显式指定，或先构建区域包）")
        print(f"==> 载入路网包推断 bbox: {pack}")
        graph = load_pack(pack)
        lats = [c[0] for c in graph.nodes.values()]
        lngs = [c[1] for c in graph.nodes.values()]
        south, west, north, east = min(lats), min(lngs), max(lats), max(lngs)
    bbox = (south, west, north, east)
    print(f"    bbox(s,w,n,e): {south:.4f}, {west:.4f}, {north:.4f}, {east:.4f}")

    tmp_dir = root / "tmp" / "terrain_zxy"
    expected = count_tiles(bbox, args.min_zoom, args.max_zoom)
    existing = sum(1 for _ in tmp_dir.glob("*/*/*.png"))
    print(f"    预期瓦片 {expected}，已有 {existing}")
    if existing < expected and not args.download:
        raise ValueError(f"瓦片不全（{existing}/{expected}）。加 --download 补齐（增量，已下载的跳过）")
    if existing < expected:
        _total, ok, missing = download_terrain(bbox, tmp_dir, args.min_zoom, args.max_zoom)
        if missing:
            print(f"    警告：{len(missing)} 个瓦片下载失败，地形将缺省（试重跑 --download 补齐）")
    pack_dir = tmp_dir
    if args.exaggerate and args.exaggerate != 1.0:
        ex = root / "tmp" / f"terrain_exag_{args.exaggerate:g}_{args.smooth:g}_r"
        ref = args.ref if args.ref is not None else median_elevation(tmp_dir)
        print(f"    相对高度放大 ×{args.exaggerate}（基准 {ref:.0f}m）→ {ex}")
        amplify_dir(tmp_dir, ex, args.exaggerate, ref, args.smooth)
        pack_dir = ex
    out = Path(args.out) if args.out else root / "tiles" / "terrain.pmtiles"
    build_pmtiles(pack_dir, out, args.min_zoom, args.max_zoom)
    print(f"==> 地形包就绪: {out}  {out.stat().st_size / 1e6:.1f} MB")
    print("    前端「地形」开关：山影(hillshade)按放大后的相对高度显山；刷路书/演示页即可。")


if __name__ == "__main__":
    main()