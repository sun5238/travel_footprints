"""海拔设色地形（hypsometric tint）：把 DEM 着色成高程晕渲底图，让"高度"一眼可辨。

背景：2D 俯视下纯山影(hillshade)对成都这种低起伏地形不够显（MapLibre 的
hillshade-exaggeration 上限为 1），用户反馈"山体高度不明显"。经典解法=等高线分层设色
（低绿→高棕白）+ 山影，这正是 OpenTopoMap 一类地形图的画法。

实现：读 ``<root>/tmp/terrain_zxy/<z>/<x>/<y>.png``（terrarium 编码的原始 DEM 瓦片，
build-terrain.sh --download 已下），逐瓦片按高程映射颜色，写
``<root>/tiles/relief/<z>/<x>/<y>.png``（普通栅格 PNG，前端 raster layer 直接读）。
不依赖 MapLibre 的 color-relief（本 vendor 版本不支持）。

纯函数 ``elev_to_rgb(elev)`` 可测。
"""

from __future__ import annotations

import argparse
from pathlib import Path

from .config import resolve_data_root

# (海拔 m, (r,g,b)) 色标；线性插值。成都平原 ~450-550m、西部山地到 ~1300m+。
_RAMP: list[tuple[float, tuple[int, int, int]]] = [
    (350.0, (232, 244, 224)),
    (500.0, (203, 231, 183)),
    (600.0, (178, 220, 152)),
    (700.0, (223, 226, 150)),
    (850.0, (233, 205, 122)),
    (1050.0, (219, 168, 106)),
    (1300.0, (200, 138, 106)),
    (1600.0, (226, 216, 210)),
]


def elev_to_rgb(elev: float) -> tuple[int, int, int]:
    """高程(m) → (r,g,b)，按 _RAMP 线性插值。纯函数，供测试。"""
    if elev <= _RAMP[0][0]:
        return _RAMP[0][1]
    if elev >= _RAMP[-1][0]:
        return _RAMP[-1][1]
    for (e0, c0), (e1, c1) in zip(_RAMP, _RAMP[1:]):
        if e0 <= elev <= e1:
            t = (elev - e0) / (e1 - e0)
            return tuple(int(round(a + (b - a) * t)) for a, b in zip(c0, c1))  # type: ignore[return-value]
    return _RAMP[-1][1]


def build_relief(tmp_dir: Path, out_dir: Path, opacity: int = 255) -> int:
    """把 tmp 下 terrarium PNG 着色成 relief PNG；返回写出瓦片数。"""
    import numpy as np
    from PIL import Image

    # 预建 0..8000m 的查找表（terrarium 有效范围），避免逐像素调 Python
    lut_e = np.arange(0, 8001, 5, dtype=np.float32)
    lut = np.array([elev_to_rgb(float(e)) for e in lut_e], dtype=np.uint8)
    lo_keys = int(lut_e[0])

    count = 0
    for png in tmp_dir.glob("*/*/*.png"):
        rel = png.relative_to(tmp_dir)
        out = out_dir / rel
        if out.exists():
            count += 1
            continue
        a = np.asarray(Image.open(png).convert("RGB")).astype(np.float32)
        elev = a[..., 0] * 256.0 + a[..., 1] + a[..., 2] / 256.0 - 32768.0
        idx = np.clip(((elev - lo_keys) / 5.0).round().astype(np.int32), 0, len(lut_e) - 1)
        rgb = lut[idx]  # (H,W,3)
        out.parent.mkdir(parents=True, exist_ok=True)
        Image.fromarray(rgb, mode="RGB").save(out, optimize=True)
        count += 1
    return count


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="DEM → 海拔设色 relief 瓦片（2D 地形底图）")
    ap.add_argument("--data-root", default=None)
    ap.add_argument("--out", default=None, help="默认 <root>/tiles/relief")
    args = ap.parse_args(argv)

    root = resolve_data_root(args.data_root)
    tmp = root / "tmp" / "terrain_zxy"
    if not tmp.exists() or not any(tmp.glob("*/*/*.png")):
        raise ValueError(f"缺 DEM 原始瓦片: {tmp}（先跑 ./scripts/build-terrain.sh --download）")
    out = Path(args.out) if args.out else root / "tiles" / "relief"
    print(f"==> 着色 relief: {tmp} → {out}")
    n = build_relief(tmp, out)
    size = sum(f.stat().st_size for f in out.glob("*/*/*.png"))
    print(f"    写出 {n} 瓦片，共 {size / 1e6:.1f} MB")


if __name__ == "__main__":
    main()