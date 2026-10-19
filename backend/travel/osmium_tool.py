"""``osmium``（osmium-tool 命令行）薄封装：PBF 级合并 / 按 bbox 裁剪。

**构建时工具**，运行期不依赖；本模块顶层只 import stdlib，实际调用走 ``subprocess``。

为什么走 PBF 级而不是"图级合并"：多个 OSM extract 在边界处会被各自裁切（way/节点
不一致），把两张**路网图**按 node id 硬拼会在接缝处断裂。``osmium`` 在 **PBF 数据层**
按 OSM id 归并节点、用 ``complete_ways`` 补齐跨界 way，产出一份正确的统一数据，
再交给 ``packbuild`` 建**一张无缝单图**——这才是跨 PBF（跨省）的正确姿势。

缺 osmium → ``OsmiumUnavailable``，调用方据此降级（单 PBF 仍可用）或明确报错。
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

# bbox 项目统一口径 (south, west, north, east)；osmium -b 要 (minlon,minlat,maxlon,maxlat)。
_BBOX_TIMEOUT_S = 900


class OsmiumUnavailable(RuntimeError):
    """本机无 osmium 可执行文件。"""


def _bin() -> str:
    path = shutil.which("osmium")
    if not path:
        raise OsmiumUnavailable(
            "缺少 osmium（osmium-tool）。跨省走廊 / 多 PBF 合并需要它：\n"
            "  macOS: brew install osmium-tool\n"
            "  Ubuntu: apt install osmium-tool"
        )
    return path


def available() -> bool:
    return shutil.which("osmium") is not None


def version() -> str | None:
    if not available():
        return None
    try:
        out = subprocess.run([_bin(), "--version"], capture_output=True, text=True, timeout=30)
        return (out.stdout or out.stderr).strip().splitlines()[0] if out.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def merge(paths: list[Path], out: Path) -> Path:
    """``osmium merge`` 多个 PBF → 一份（按 OSM id 归并，无接缝）。"""
    if len(paths) < 1:
        raise ValueError("merge 需要至少一个 PBF")
    out.parent.mkdir(parents=True, exist_ok=True)
    cmd = [_bin(), "merge", "--overwrite", "-f", "pbf", "-o", str(out), *[str(p) for p in paths]]
    _run(cmd)
    return out


def extract(
    pbf: Path,
    out: Path,
    bbox: tuple[float, float, float, float],
    strategy: str = "complete_ways",
) -> Path:
    """``osmium extract`` 按 bbox 裁一块（``bbox`` 为 (s,w,n,e) → -b w,s,e,n）。

    ``complete_ways`` 保证跨界 way 被补全（含框外端点节点），避免缝隙。
    """
    s, w, n, e = bbox
    out.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        _bin(), "extract", "--overwrite", f"--strategy={strategy}",
        "-b", f"{w},{s},{e},{n}", "-o", str(out), str(pbf),
    ]
    _run(cmd)
    return out


def extract_polygon(
    pbf: Path,
    out: Path,
    polygon: dict[str, Any],
    strategy: str = "complete_ways",
) -> Path:
    """``osmium extract`` 按**多边形**裁一块（``polygon`` 为 WGS84 GeoJSON 对象）。

    用于走廊带状裁剪：外接矩形对斜向走廊冗余可达 2–3 倍，带状多边形能把喂给 pyrosm 的
    数据砍掉一半左右。GeoJSON 落成 ``out`` 同目录的临时 ``.geojson``（osmium 靠后缀识别
    格式），同样用 ``complete_ways`` 补齐跨界 way，不产生缝隙。
    """
    out.parent.mkdir(parents=True, exist_ok=True)
    poly_path = out.with_suffix(".geojson")
    poly_path.write_text(json.dumps(polygon), encoding="utf-8")
    cmd = [
        _bin(), "extract", "--overwrite", f"--strategy={strategy}",
        "-p", str(poly_path), "-o", str(out), str(pbf),
    ]
    _run(cmd)
    return out


def _run(cmd: list[str]) -> None:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=_BBOX_TIMEOUT_S)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"osmium 超时: {' '.join(cmd[:3])}…") from exc
    if proc.returncode != 0:
        raise RuntimeError(f"osmium 失败（{proc.returncode}）: {proc.stderr.strip()[:400]}")