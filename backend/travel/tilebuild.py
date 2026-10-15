"""PBF→区域底图 pmtiles 切片工具（M3 路书底图，§7 三产物之 2 → 多区域并集）。

构建时调外部二进制 tilemaker（非 Python 库——业界无纯 Python MVT 切片等价物），
将已下载的 OSM PBF extract 切成 `.pmtiles` 矢量瓦片包，供后端并集路由按 bbox 服务。

两档产物：
- **低档（持久）**：省全域 z0–10 → ``regions/<province>_low.pmtiles``，登记 ``regions/index.json``；
- **高档（临时）**：0.5° 网格格 z11–16 → ``tmp/tiles_hi/<cell>.pmtiles``（退出/启动即清，不登记）。

与 `packbuild.py` 同源（同一份 PBF），共享下载/版本管理骨架（§7.1）。
本模块只负责"调 tilemaker"，不复杂数据处理——切片逻辑由 tilemaker + 其
随包 process.lua/config.json（OpenMapTiles schema）完成。

pyrosm 不是本模块依赖（路网抽取在 packbuild 那条线，§7.2 产物 1）。
"""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Callable

from .config import resolve_data_root
from .tilemanifest import upsert_region
from .tileserver import enforce_temp_cap, read_header, record_temp_use

# tilemaker 随包配置（仿 OpenMapTiles schema，仓库自带，随本模块分发）。
_PROFILES_DIR = Path(__file__).resolve().parent / "tile_profiles"

# 高档 0.5° 网格（与前端 logic_routebook.gridCellsOf 语义一致）
GRID_DEG = 0.5
# 高档封顶 zoom（与 tile_profiles/cycling.json settings.maxzoom 对齐）
HIGH_MAXZOOM = 16
# 低档 zoom 上限（省全域 z0–10）
LOW_MAXZOOM = 10
# 大 bbox（> 该跨度°）高档默认回落 14（省体积），除非显式 --maxzoom
BIG_BBOX_SPAN = 1.0

# 切片进度回调：(message, fraction 0–1) -> None
Progress = Callable[[str, float], None]


# ---------- 网格（0.5° 全局格；与前端 gridCellsOf 语义对齐） ----------

def _cell_index(v: float) -> int:
    return math.floor(v / GRID_DEG)


def _cell_key(i: int, j: int) -> str:
    return f"{i * GRID_DEG:.1f}_{j * GRID_DEG:.1f}"


def grid_cell(lat: float, lng: float) -> str:
    """坐标 → 所在 0.5° 网格格键（西南角，如 ``"30.5_103.5"``）。"""
    return _cell_key(_cell_index(lat), _cell_index(lng))


def cells_of_bbox(bbox_swnE: tuple[float, float, float, float]) -> list[str]:
    """bbox (s,w,n,e) 覆盖到的全部 0.5° 网格格（向外吸附，含边界）。"""
    s, w, n, e = bbox_swnE
    i0, i1 = _cell_index(s), _cell_index(n)
    j0, j1 = _cell_index(w), _cell_index(e)
    return [_cell_key(i, j) for i in range(i0, i1 + 1) for j in range(j0, j1 + 1)]


def cell_bounds(cell: str) -> tuple[float, float, float, float]:
    """网格格键（``"30.5_103.5"``）→ 该格 bbox **(s,w,n,e)**（与 ``grid_cell`` 互逆）。"""
    s_str, w_str = cell.split("_")
    s, w = float(s_str), float(w_str)
    return (s, w, s + GRID_DEG, w + GRID_DEG)


# ---------- 口径转换 ----------

def region_bbox_to_tilemaker(
    bbox_swnE: tuple[float, float, float, float],
) -> tuple[float, float, float, float]:
    """**(s,w,n,e) → (minlon,minlat,maxlon,maxlat)**——唯一转换点（tilemaker/pyrosm 口径）。"""
    s, w, n, e = bbox_swnE
    return (w, s, e, n)


def _province_from_pbf(pbf: Path) -> str:
    """``sichuan-261006.osm.pbf`` → ``sichuan``（低档存档 id/label）。"""
    name = pbf.name
    for suf in (".osm.pbf", ".pbf"):
        if name.endswith(suf):
            name = name[: -len(suf)]
            break
    return (name.split("-")[0] or "region").strip() or "region"


# ---------- profile ----------

def _profile_path(profile: str) -> Path:
    return _PROFILES_DIR / f"{profile}.json"


def profile_maxzoom(profile: str) -> int:
    """读 profile 的 ``settings.maxzoom``（缺省 14）。"""
    try:
        data = json.loads(_profile_path(profile).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 14
    return int((data.get("settings") or {}).get("maxzoom", 14))


def _ensure_tilemaker() -> str:
    """定位 tilemaker 二进制；缺失给清晰指引（仿 packbuild 的 pyrosm 缺失风格）。"""
    tilemaker = shutil.which("tilemaker")
    if tilemaker is None:
        raise ValueError(
            "切片底图需要外部二进制 tilemaker（非 Python 库）："
            "brew install cmake boost lua shapelib 后 "
            "从 https://github.com/systemed/tilemaker 源码 cmake/make 编译，"
            "把 tilemaker 放进 PATH。详见 scripts/build-tiles.sh。"
        )
    return tilemaker


def _config_for_maxzoom(profile: str, maxzoom: int | None, tmpdir: Path) -> Path:
    """返回 tilemaker ``--config`` 路径；``maxzoom`` 非空且与 profile 不同 → 生成临时 config。

    tilemaker 无 CLI ``--maxzoom``，故把 profile.json 的 ``settings.maxzoom`` / ``basezoom``
    与逐层 ``maxzoom``（clamp 到不超过该值）改写后落一个临时 config。``.lua`` process 不变。

    注意：tilemaker 硬性要求 ``maxzoom <= basezoom``，故覆盖时把 ``basezoom`` 一并设为该
    ``maxzoom``（低档 z0–10 也用 basezoom=10，避免按 z16 细节算低档、白增体积）。
    """
    config = _profile_path(profile)
    if maxzoom is None:
        return config
    try:
        data = json.loads(config.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"profile 配置不可读: {config}") from exc
    settings = data.setdefault("settings", {})
    if int(settings.get("maxzoom", -1)) == maxzoom and int(settings.get("basezoom", 0)) >= maxzoom:
        return config
    settings["maxzoom"] = maxzoom
    settings["basezoom"] = maxzoom
    for layer in (data.get("layers") or {}).values():
        if isinstance(layer, dict) and "maxzoom" in layer:
            try:
                layer["maxzoom"] = min(int(layer["maxzoom"]), maxzoom)
            except (TypeError, ValueError):
                pass
    tmp = tmpdir / f"{profile}.maxzoom{maxzoom}.json"
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return tmp


def slice_pbf(
    pbf_path: Path,
    out_path: Path,
    profile: str = "cycling",
    bbox: tuple[float, float, float, float] | None = None,
    maxzoom: int | None = None,
) -> Path:
    """调 tilemaker 把 PBF 切成 .pmtiles（**原子落盘**）。

    - profile 选 tile_profiles/<profile>.{json,lua} 作 tilemaker 的 --config/--process；
    - ``bbox=(minlon,minlat,maxlon,maxlat)`` 只切该框内（tilemaker 口径）；
    - ``maxzoom`` 覆盖 profile 的 settings.maxzoom（生成临时 config）；
    - 先写同目录 ``*.tmp.pmtiles`` → 校验非空 → ``os.replace`` 原子替换（路由绝不读半成品）。
    """
    if not pbf_path.exists():
        raise ValueError(f"PBF 文件不存在: {pbf_path}")

    process = _PROFILES_DIR / f"{profile}.lua"
    if not _profile_path(profile).exists() or not process.exists():
        raise ValueError(
            f"未知 profile 或配置缺失: {profile}（期望 {_PROFILES_DIR}/{profile}.json + .lua）"
        )

    tilemaker = _ensure_tilemaker()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path = out_path.resolve()
    pbf_path = pbf_path.resolve()

    with tempfile.TemporaryDirectory(prefix="tilebuild_") as td:
        config = _config_for_maxzoom(profile, maxzoom, Path(td))
        # 临时输出仍以 .pmtiles 结尾——tilemaker 按扩展名认输出格式
        tmp_out = out_path.with_name(f"{out_path.stem}.{os.getpid()}.tmp.pmtiles")
        cmd = [
            tilemaker,
            "--input", str(pbf_path),
            "--output", str(tmp_out),
            "--config", str(config),
            "--process", str(process),
        ]
        if bbox is not None:
            minlon, minlat, maxlon, maxlat = bbox
            cmd += ["--bbox", f"{minlon},{minlat},{maxlon},{maxlat}"]
        # tilemaker 切片时输出海量 progress 行。若 piped stdout/stderr 不被读，缓冲区满会阻塞
        # tilemaker 写、Python 父进程 dry-waiting，进而 SIGKILL 死锁。故直通父进程 stdout/stderr，
        # 让 progress 自然流走（终端可见进度，不缓冲）。
        print(f"==> tilemaker 切片: {pbf_path.name} → {out_path}  (maxzoom={maxzoom or 'profile默认'})")
        try:
            subprocess.run(cmd, check=True, stdout=None, stderr=None)
        except subprocess.CalledProcessError as exc:
            tmp_out.unlink(missing_ok=True)
            raise ValueError(f"tilemaker 切片失败（exit {exc.returncode}）") from exc
        if not tmp_out.exists() or tmp_out.stat().st_size == 0:
            tmp_out.unlink(missing_ok=True)
            raise ValueError(f"tilemaker 跑完但产物无效: {tmp_out}")
        os.replace(tmp_out, out_path)
    return out_path


def _rel(root: Path, p: Path) -> str:
    """相对数据根的路径（都 resolve 后比较，兼容 /tmp→/private/tmp 符号链接）；不在根下则用绝对。"""
    try:
        return str(Path(p).resolve().relative_to(Path(root).resolve()))
    except ValueError:
        return str(Path(p))


def _make_low_manifest_entry(root: Path, out: Path, pbf: Path, profile: str, maxzoom: int) -> None:
    """低档落盘后登记 manifest（读 header 取准 bbox/zoom）。"""
    h = read_header(out)
    entry = {
        "id": _province_from_pbf(pbf),
        "label": _province_from_pbf(pbf),
        "path": _rel(root, out),
        "bbox": list(h["bounds"]),  # (s,w,n,e)
        "minzoom": h["minzoom"],
        "maxzoom": h["maxzoom"],
        "profile": profile,
        "pbf": _rel(root, pbf),
        "pbf_mtime": pbf.stat().st_mtime if pbf.exists() else None,
        "built_at": time.time(),
        "size_bytes": out.stat().st_size,
        "eff_maxzoom": maxzoom,
    }
    upsert_region(root, entry)


def slice_low_and_high(
    root: Path,
    pbf: Path,
    cells: list[str],
    profile: str = "cycling",
    progress: Progress | None = None,
) -> tuple[Path, Path]:
    """确保两档底图就绪：低档省全域 z0–10（缺则切、登记 manifest）+ 高档给定格 z11–16。

    切片核心的**唯一实现**——``/api/tiles/ensure`` 后台任务与 ``/api/pbf/download`` 共用；
    ``region_acquirers._ensure_vector_tiles`` 亦转调本函数（消除重复）。返回 ``(low_path, temp_dir)``。

    ``progress(msg, frac)`` 为可选回调（0–1，仅覆盖切片阶段）。
    """
    root = Path(root)
    province = _province_from_pbf(pbf)
    low = root / "regions" / f"{province}_low.pmtiles"
    if not low.exists():
        if progress:
            progress("切省低档（z0–10）…", 0.4)
        slice_pbf(pbf, low, profile=profile, bbox=None, maxzoom=LOW_MAXZOOM)
        _make_low_manifest_entry(root, low, pbf, profile, LOW_MAXZOOM)

    temp_dir = root / "tmp" / "tiles_hi"
    n = len(cells)
    for i, cell in enumerate(cells):
        target = temp_dir / f"{cell}.pmtiles"
        if target.exists():
            record_temp_use(cell)
            continue
        if progress:
            progress(f"切 {cell}（z11–16）…", 0.5 + 0.5 * i / max(1, n))
        s, w, nt, e = cell_bounds(cell)
        slice_pbf(pbf, target, profile=profile, bbox=(w, s, e, nt), maxzoom=HIGH_MAXZOOM)
        record_temp_use(cell)
    enforce_temp_cap(root, keep_cells=set(cells))
    return low, temp_dir


def main(argv: list[str] | None = None) -> None:
    import argparse

    ap = argparse.ArgumentParser(description="切 OSM PBF → 区域底图 pmtiles（多区域并集）")
    ap.add_argument("--pbf", required=True, help="OSM PBF extract 路径（Geofabrik/BBBike，与 build-routing-pack 共享同份 PBF）")
    ap.add_argument("--root", default=None, help="数据根（默认 resolve_data_root()，即 TRAVEL_DATA_ROOT 或 ./travel_data）")
    ap.add_argument("--out", default=None, help="显式输出 pmtiles 路径（纯手动；给定则不走 --low/默认高档布局）")
    ap.add_argument("--profile", default="cycling", help="切片 profile（默认 cycling；tile_profiles/<name>.{json,lua}）")
    ap.add_argument("--bbox", default=None, help="只切该框内：minlon,minlat,maxlon,maxlat（逗号分隔）")
    ap.add_argument("--low", action="store_true", help="低档：切全域 z0–10 → regions/<province>_low.pmtiles 并登记 manifest")
    ap.add_argument("--maxzoom", type=int, default=None, help="切片 maxzoom 上限（低档默认 10；高档默认 profile maxzoom，大 bbox 回落 14）")
    args = ap.parse_args(argv)

    pbf = Path(args.pbf)
    root = Path(args.root) if args.root else resolve_data_root()
    bbox_tm = tuple(float(x) for x in args.bbox.split(",")) if args.bbox else None
    if bbox_tm is not None and len(bbox_tm) != 4:
        raise SystemExit("--bbox 需 4 个数：minlon,minlat,maxlon,maxlat")

    register_low = False
    if args.out:
        out = Path(args.out)
        maxzoom = args.maxzoom
    elif args.low:
        province = _province_from_pbf(pbf)
        out = root / "regions" / f"{province}_low.pmtiles"
        maxzoom = args.maxzoom if args.maxzoom is not None else LOW_MAXZOOM
        register_low = True
    else:
        if bbox_tm is None:
            raise SystemExit("高档切片需 --bbox（0.5° 格）或显式 --out")
        # tilemaker 口径 → (s,w,n,e)，取中心定 0.5° 格名
        minlon, minlat, maxlon, maxlat = bbox_tm
        cell = grid_cell((minlat + maxlat) / 2, (minlon + maxlon) / 2)
        out = root / "tmp" / "tiles_hi" / f"{cell}.pmtiles"
        if args.maxzoom is not None:
            maxzoom = args.maxzoom
        else:
            span = max(maxlon - minlon, maxlat - minlat)
            maxzoom = 14 if span > BIG_BBOX_SPAN else profile_maxzoom(args.profile)

    result = slice_pbf(pbf, out, args.profile, bbox=bbox_tm, maxzoom=maxzoom)
    size_mb = result.stat().st_size / (1024 * 1024)
    print(f"pmtiles 写出: {result}  {size_mb:.1f} MB")

    if register_low:
        _make_low_manifest_entry(root, result, pbf, args.profile, maxzoom or LOW_MAXZOOM)
        print(f"已登记 manifest: {root / 'regions' / 'index.json'}")


if __name__ == "__main__":
    main()