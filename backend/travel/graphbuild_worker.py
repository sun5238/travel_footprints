"""子进程建图的入口：``python -m travel.graphbuild_worker <spec.json>``。

**为什么单独开进程**：建图的主要内存峰值来自 pyrosm/pandas（实测读一个 18MB 裁剪片
峰值 ~2.7GB），而且进程释放后 OS 往往不回收。把建图隔离到子进程，**进程退出即归还
全部内存**，父进程（常驻服务）只读回 ~百 MB 的 CSR 数组。

spec.json: ``{"pbfs": [...], "bbox": [minlon,minlat,maxlon,maxlat]|null,
"corridor": {points, buffer_km} | {anchor, radius_km} | null, "workdir": str|null,
"out": str, "sidecar_out": str|null}``
产物：``out`` 处的 :func:`travel.routing.dump_graph_binary` 二进制 + ``sidecar_out`` 处的
POI 侧车 JSON（抽不出则没有这个文件）。

``corridor`` 给了就走**多边形走廊裁剪**（shapely 在这里才 import 得到，见
``packbuild.corridor_polygon``）；成形失败退回 ``bbox`` 矩形裁剪——性能回退可以接受，
建不出图不行。

POI 侧车从**同一张裁出来的片**上抽（见 :func:`_build_sidecar_safe`）：这是唯一划算的
抽法，因为 pyrosm 不论 bbox 多小都要通扫整个输入文件。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path


def _build_sidecar_safe(
    read_path: Path,
    out: Path,
    bbox: tuple[float, float, float, float] | None,
    clipped: bool,
) -> bool:
    """在已裁好的片上抽 POI 侧车；返回是否产出。

    **失败一律不抛**：侧车只服务评分（风景维度），建图才是主产物——让抽取出错把整条
    路线规划带崩，和一个可选的评分维度根本不成比例。

    ``clipped=False``（本机无 osmium，拿到的还是整块省 PBF）直接跳过：pyrosm 不论 bbox
    多小都通扫整个文件，那样要 ~22s，比建图本身还贵，宁可没有风景分。

    ``bbox`` 必须是**走廊矩形**：侧车靠它向 ``score_scenery`` 声明"我覆盖这一片"，
    声明宽了就是在说谎（见 ``PoiSidecar.aligned_with``）。
    """
    if not clipped or bbox is None:
        return False
    try:
        from .poi_sidecar import build_sidecar

        # get_data_by_custom_criteria 只补 way 不补 relation：贴着带边的湖/公园多边形
        # 可能缺角。对"沿线 ~100m 邻近"判定基本无影响（带边离路线约一个 buffer 宽）。
        build_sidecar(read_path, out, bbox=bbox)
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"POI 侧车抽取失败，评分将缺风景维度：{exc}", file=sys.stderr)
        out.unlink(missing_ok=True)
        return False


def main(argv: list[str] | None = None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    if not argv:
        print("用法: python -m travel.graphbuild_worker <spec.json>", file=sys.stderr)
        return 2
    spec = json.loads(Path(argv[0]).read_text(encoding="utf-8"))

    from .packbuild import clip_pbfs_multi, corridor_polygon, osm_to_graph
    from .routing import dump_graph_binary

    bbox = tuple(spec["bbox"]) if spec.get("bbox") else None
    workdir = Path(spec["workdir"]) if spec.get("workdir") else None
    polygon = None
    if spec.get("corridor"):
        try:
            polygon = corridor_polygon(spec["corridor"])
        except Exception as exc:  # noqa: BLE001
            # 多边形是**纯提速**：缺 shapely、几何退化、GEOS 报错……一律退回矩形裁剪。
            # 这里宽catch是刻意的——裁剪退化的代价是慢几秒，抛出去的代价是整条路线
            # 直接报"无可用路网图"（父进程只把非零退出码当失败，故留个 stderr 痕迹）。
            print(f"走廊多边形裁剪不可用，退回矩形：{exc}", file=sys.stderr)
            polygon = None

    pbfs = [Path(p) for p in spec["pbfs"]]
    read_path, py_bbox = clip_pbfs_multi(pbfs, bbox, workdir=workdir, polygon=polygon)
    sidecar_out = spec.get("sidecar_out")
    if sidecar_out:
        _build_sidecar_safe(
            read_path,
            Path(sidecar_out),
            # 已是 (s,w,n,e)；给侧车声明的是**走廊矩形**，不是带多边形。
            (bbox[1], bbox[0], bbox[3], bbox[2]) if bbox else None,
            clipped=read_path != pbfs[0],
        )

    dump_graph_binary(osm_to_graph(read_path, py_bbox), Path(spec["out"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())