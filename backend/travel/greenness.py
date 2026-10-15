"""Sentinel-2 NDVI 绿度 vs WorldCover 林荫——对照 spike (M5)。

背景：WorldCover 10m 离散分类对成都城区/公园欠分（青龙湖环湖绿道只判 ~1% 浓荫）。
本模块用 Sentinel-2 L2A 同期（2021-08-17 夏）的 B04(红)/B08(近红外) 算 NDVI——
真正"卫星影像派生"的连续绿度，沿线 5×5 方窗取树冠占比(NDVI≥阈值) 与 WorldCover 树冠占比
并排对照，回答"换连续绿度源是否明显更贴"。

数据源：AWS Open Data `sentinel-s2-l2a`（免费匿名，L2A 已大气校正 + 云掩膜）。
本环境内 httpx / GDAL 直连该 host 不稳定（curl CLI 稳），故下载走 curl 子进程。
只对少量关注路段（青龙湖/兴隆湖/城区核心/都江堰山地）采样，避免全走廊 10m 阵列内存
爆炸，结论不受影响。

对照口径统一：两类都表达成"路侧 5×5 方窗(≈±20m)内 树/冠像素占比"——
WorldCover 用 ``class==10``；NDVI 用 ``NDVI>=0.55`` 判冠（0.40 为"绿"另报，连续均值单独报）。
"""

from __future__ import annotations

import argparse
import math
import subprocess
from pathlib import Path
from typing import Any, Iterable, Sequence

from .config import resolve_data_root
from .routing import RoutingGraph, load_pack
from .treecover import (
    MAX_SAMPLES_PER_SEG,
    TreeCoverReader,
    _segment_densities,
    _undirected_edges,
    _resample_segment,
    tile_name_for,
)

S2_BASE = "https://sentinel-s2-l2a.s3.amazonaws.com"
# 成都 2021-08-02（夏，L2A，云≤1%，选云最少的场景）——8/17 那景 96% 云不可用
S2_SCENE = "tiles/48/R/VU/2021/8/2/0/R10m"

_THRESH_CANOPY = 0.55  # NDVI 判"树冠"阈值
_THRESH_GREEN = 0.40   # NDVI 判"绿"阈值
_PATCH_R = 2           # 5×5 方窗
_PAD_PX = 12
_BATCH = 65536

# 关注路段（(south, west, north, east)，取值贴合 pack 覆盖的走廊）
FOCUS = {
    "青龙湖公园绿道": (30.62, 104.16, 30.69, 104.22),
    "兴隆湖片区": (30.50, 104.07, 30.55, 104.13),
    "城区核心(春熙一带)": (30.60, 104.02, 30.67, 104.09),
    "都江堰/青城山山地": (30.83, 103.55, 31.06, 103.75),
}


def download_scene(dest: Path, retries: int = 6) -> Path:
    """下载 B04+B08（R10m）到 dest；已存在非空跳过。该 AWS host 间歇不通，带重试。"""
    import time

    dest.mkdir(parents=True, exist_ok=True)
    for band in ("B04", "B08"):
        out = dest / f"{band}.jp2"
        if out.exists() and out.stat().st_size > 0:
            continue
        url = f"{S2_BASE}/{S2_SCENE}/{band}.jp2"
        ok = False
        for i in range(retries):
            r = subprocess.run(["curl", "-s", "-o", str(out), "--max-time", "120", url], capture_output=True)
            if r.returncode == 0 and out.exists() and out.stat().st_size > 10000:
                ok = True
                break
            time.sleep(3 * (i + 1))
        if not ok:
            out.unlink(missing_ok=True)
            raise ValueError(f"Sentinel-2 {band} 下载失败（host 间歇不通）：{url}")
        print(f"  {out.name}: {out.stat().st_size / 1e6:.1f} MB")
    return dest


def ndvi_tree_fraction(ndvi: Sequence[float], thresh: float = _THRESH_CANOPY) -> float | None:
    """一个 5×5 窗口 NDVI 阵列里 ≥阈值 的占比；空 → None。纯函数，供测试。"""
    vals = [v for v in ndvi if v == v]
    return (sum(1.0 for v in vals if v >= thresh) / len(vals)) if vals else None


class NdviReader:
    """Sentinel-2 B04/B08 区域窗 → NDVI 阵列，批量 5×5 树冠占比采样。

    与 TreeCoverReader 保持同鸭子接口 ``density(lats, lngs)``（出窗点 → None）。
    UTM(32648) 带内由 lat/lng 经 rasterio.warp 转回像元坐标。
    """

    def __init__(self, b04: Path, b08: Path):
        import rasterio

        self.src04 = rasterio.open(str(b04))
        self.src08 = rasterio.open(str(b08))
        if self.src04.crs != self.src08.crs:
            raise ValueError("B04/B08 CRS 不一致")
        self.crs = self.src04.crs
        self.transform = self.src04.transform
        self._ndvi: Any = None
        self._row0 = 0
        self._col0 = 0

    def _to_pixels(self, lats: Sequence[float], lngs: Sequence[float]) -> tuple[Any, Any]:
        """lat/lng → (row, col)（切片局部坐标，ndarray）。"""
        import numpy as np
        from rasterio.crs import CRS
        from rasterio import warp

        xs, ys = warp.transform(CRS.from_epsg(4326), self.crs, list(lngs), list(lats))
        xs = np.asarray(xs, dtype=np.float64)
        ys = np.asarray(ys, dtype=np.float64)
        inv = ~self.transform
        cols = inv.a * xs + inv.b * ys + inv.c - self._col0
        rows = inv.d * xs + inv.e * ys + inv.f - self._row0
        return np.rint(cols).astype(np.int64), np.rint(rows).astype(np.int64)

    def read_window(self, south: float, west: float, north: float, east: float, pad_px: int = _PAD_PX) -> None:
        """读 bbox(s,w,n,e) 外包 NDVI 窗进内存（原生 10m，float32）。"""
        import numpy as np
        from rasterio.crs import CRS
        from rasterio import warp
        from rasterio.windows import Window

        np_ = np
        xs, ys = warp.transform(CRS.from_epsg(4326), self.crs, [west, east], [north, south])
        inv = ~self.transform

        def to_px(x: float, y: float) -> tuple[int, int]:
            col = int(round(inv.a * x + inv.b * y + inv.c, 0))
            row = int(round(inv.d * x + inv.e * y + inv.f, 0))
            return row, col

        r_t, c_l = to_px(xs[0], ys[0])  # (W, N) 左上
        r_b, c_r = to_px(xs[1], ys[1])  # (E, S) 右下
        out_x = max(r_t, r_b) < 0 or min(r_t, r_b) >= self.src04.height
        out_y = max(c_l, c_r) < 0 or min(c_l, c_r) >= self.src04.width
        if out_x or out_y:
            raise ValueError("区域在场景瓦片覆盖范围之外（需用其他 Sentinel 瓦片）")
        r0 = max(0, min(r_t, r_b) - pad_px)
        r1 = min(self.src04.height - 1, max(r_t, r_b) + pad_px)
        c0 = max(0, min(c_l, c_r) - pad_px)
        c1 = min(self.src04.width - 1, max(c_l, c_r) + pad_px)
        win = Window(col_off=int(c0), row_off=int(r0), width=int(c1 - c0) + 1, height=int(r1 - r0) + 1)
        b04 = self.src04.read(1, window=win).astype(np_.float32)
        b08 = self.src08.read(1, window=win).astype(np_.float32)
        den = b04 + b08
        ndvi = np_.zeros_like(b04)
        ok = den > 0
        ndvi[ok] = (b08 - b04)[ok] / den[ok]
        self._ndvi = ndvi
        self._row0 = int(r0)
        self._col0 = int(c0)

    def density(
        self,
        lats: Sequence[float],
        lngs: Sequence[float],
        thresh: float = _THRESH_CANOPY,
    ) -> Iterable[float | None]:
        """批量 5×5 方窗 ≥thresh 占比；中心出窗 → None。"""
        import numpy as np

        if self._ndvi is None:
            raise RuntimeError("NdviReader 未 read_window")
        np_ = np
        cols_i, rows_i = self._to_pixels(lats, lngs)
        H, W = self._ndvi.shape
        inside = (rows_i >= 0) & (rows_i < H) & (cols_i >= 0) & (cols_i < W)
        out = np_.full(len(cols_i), np_.nan, dtype=np_.float32)
        rng = np_.arange(-_PATCH_R, _PATCH_R + 1)
        for lo in range(0, len(cols_i), _BATCH):
            hi = min(lo + _BATCH, len(cols_i))
            r_b = rows_i[lo:hi, None] + rng[None, :]
            c_b = cols_i[lo:hi, None] + rng[None, :]
            r_b3 = r_b[:, :, None]
            c_b3 = c_b[:, None, :]
            ok = (r_b3 >= 0) & (r_b3 < H) & (c_b3 >= 0) & (c_b3 < W)
            vc = ok.sum(axis=(1, 2))
            patch = self._ndvi[
                np_.clip(r_b, 0, H - 1)[:, :, None],
                np_.clip(c_b, 0, W - 1)[:, None, :],
            ]
            prob = (patch >= thresh) & ok
            tc = prob.sum(axis=(1, 2))
            dens = tc.astype(np_.float32) / np_.maximum(vc.astype(np_.float32), 1.0)
            out[lo:hi] = np_.where(inside[lo:hi], dens, np_.nan)
        return iter([None if v != v else float(v) for v in out.tolist()])


def compare_region(
    wc: TreeCoverReader,
    ndvi: NdviReader,
    edges: list[Any],
) -> dict[str, Any]:
    """对一个区域内的边集：并行算 WC 树冠与 NDVI 绿度 → 汇总 km-加权均值。"""
    seg_samples = [_resample_segment(e[2][0], e[2][1], e[3][0], e[3][1], 25.0, MAX_SAMPLES_PER_SEG) for e in edges]
    pts = [p for s in seg_samples for p in s]
    if not pts:
        return {"edges": 0, "km": 0.0}
    lats = [p[0] for p in pts]
    lngs = [p[1] for p in pts]
    # WC 树冠占比：每段均值
    wc_fracs = _segment_densities(wc, seg_samples)
    ndvi_can = list(ndvi.density(lats, lngs, _THRESH_CANOPY))
    ndvi_green = list(ndvi.density(lats, lngs, _THRESH_GREEN))
    # 再把点密度折回每段均值
    def collapse(dens_list, seg_lens):
        out = []
        idx = 0
        for n in seg_lens:
            chunk = dens_list[idx:idx + n]
            vals = [d for d in chunk if d is not None]
            idx += n
            out.append((sum(vals) / len(vals)) if vals else None)
        return out

    lengths = [len(s) for s in seg_samples]
    ndvi_can_seg = collapse(ndvi_can, lengths)
    ndvi_green_seg = collapse(ndvi_green, lengths)

    def wmean(vals, kms):
        pairs = [(v, k) for v, k in zip(vals, kms) if v is not None and k > 0]
        return (sum(v * k for v, k in pairs) / sum(k for _, k in pairs)) if pairs else None

    kms = [e[4] / 1000.0 for e in edges]
    wc_mean = wmean(wc_fracs, kms)
    return {
        "edges": len(edges),
        "km": round(sum(kms), 1),
        "wc_tree": round(wc_mean, 3) if wc_mean is not None else None,
        "ndvi_canopy": round(wmean(ndvi_can_seg, kms), 3) if wmean(ndvi_can_seg, kms) is not None else None,
        "ndvi_green": round(wmean(ndvi_green_seg, kms), 3) if wmean(ndvi_green_seg, kms) is not None else None,
    }


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="Sentinel-2 NDVI vs WorldCover 林荫对照")
    ap.add_argument("--data-root", default=None)
    ap.add_argument("--region", default="chengdu")
    ap.add_argument("--download", action="store_true", help="B04/B08 缺失时自动下载(~32MB/带)")
    args = ap.parse_args(argv)

    root = resolve_data_root(args.data_root)
    pack = root / "regions" / args.region / "pack.json"
    if not pack.exists():
        pack = root / "routing" / "pack.json"
    if not pack.exists():
        raise ValueError(f"路网包不存在: {pack}")
    print(f"==> 载入路网包: {pack}")
    graph = load_pack(pack)
    lats = [c[0] for c in graph.nodes.values()]
    lngs = [c[1] for c in graph.nodes.values()]

    tile = tile_name_for((min(lats) + max(lats)) / 2, (min(lngs) + max(lngs)) / 2)
    wc_tif = root / "worldcover" / f"{tile}.tif"
    if not wc_tif.exists():
        raise ValueError(f"WorldCover 瓦片缺失: {wc_tif}（先跑 build-treecover.sh --download）")
    wc = TreeCoverReader(wc_tif)
    wc.read_window(min(lats) - 0.01, min(lngs) - 0.01, max(lats) + 0.01, max(lngs) + 0.01)

    scene = root / "s2" / "VU_20210802_R10m"
    if not (scene / "B04.jp2").exists() and not args.download:
        raise ValueError(f"Sentinel-2 波段缺失: {scene}。加 --download 自动下载(~32MB)")
    if not (scene / "B04.jp2").exists():
        download_scene(scene)
    ndvi = NdviReader(scene / "B04.jp2", scene / "B08.jp2")

    # 全无向边（带端点坐标），用中点做区域过滤
    all_edges = [
        (a, b, graph.nodes[a], graph.nodes[b], d, c)
        for (a, b, d, c) in _undirected_edges(graph)
    ]

    print(f"    无向边 {len(all_edges)}")
    print(f"==> Sentinel-2 场景: {S2_SCENE}")
    print(f"\n注意：NDVI 单日 {S2_SCENE.split('/')[5]}-{S2_SCENE.split('/')[6]}-{S2_SCENE.split('/')[7]}（夏季，按云量元数据挑最低云场景）。口径=路侧5×5方窗占比。")
    header = f"{'路段':<20}{'段数':>6}{'km':>7}  {'WC树冠':>7}{'NDVI≥0.55(冠)':>13}{'NDVI≥0.40(绿)':>13}"
    print(header)
    print("-" * len(header))
    for name, (s, w, n, e) in FOCUS.items():
        edges_in = [
            x for x in all_edges
            if s <= (x[2][0] + x[3][0]) / 2 <= n and w <= (x[2][1] + x[3][1]) / 2 <= e
        ]
        if not edges_in:
            print(f"{name:<20} 区域内无路网段")
            continue
        sample = edges_in[:400]  # 每区域最多 400 段（够定信号，控开销）
        try:
            ndvi.read_window(s - 0.002, w - 0.002, n + 0.002, e + 0.002)
        except ValueError as exc:
            print(f"{name:<20} {str(exc)}，跳过")
            continue
        r = compare_region(wc, ndvi, sample)
        wc_s = f"{r['wc_tree']:.3f}" if r["wc_tree"] is not None else "-"
        nc_s = f"{r['ndvi_canopy']:.3f}" if r["ndvi_canopy"] is not None else "-"
        ng_s = f"{r['ndvi_green']:.3f}" if r["ndvi_green"] is not None else "-"
        print(f"{name:<20}{r['edges']:>6}{r['km']:>7.1f}  {wc_s:>7}  {nc_s:>13}  {ng_s:>13}")

    wc.close()
    ndvi.src04.close()
    ndvi.src08.close()
    print("\n对照口径：0=全无(<10%绿)，0.1-0.4 疏，0.4-0.7 中，≥0.7 浓。")


if __name__ == "__main__":
    main()