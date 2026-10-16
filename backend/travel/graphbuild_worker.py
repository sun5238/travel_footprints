"""子进程建图的入口：``python -m travel.graphbuild_worker <spec.json>``。

**为什么单独开进程**：建图的主要内存峰值来自 pyrosm/pandas（实测读一个 18MB 裁剪片
峰值 ~2.7GB），而且进程释放后 OS 往往不回收。把建图隔离到子进程，**进程退出即归还
全部内存**，父进程（常驻服务）只读回 ~百 MB 的 CSR 数组。

spec.json: ``{"pbfs": [...], "bbox": [minlon,minlat,maxlon,maxlat]|null, "workdir": str|null, "out": str}``
产物：``out`` 处的 :func:`travel.routing.dump_graph_binary` 二进制。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    if not argv:
        print("用法: python -m travel.graphbuild_worker <spec.json>", file=sys.stderr)
        return 2
    spec = json.loads(Path(argv[0]).read_text(encoding="utf-8"))

    from .packbuild import pbf_to_graph_multi
    from .routing import dump_graph_binary

    bbox = tuple(spec["bbox"]) if spec.get("bbox") else None
    workdir = Path(spec["workdir"]) if spec.get("workdir") else None
    graph = pbf_to_graph_multi(
        [Path(p) for p in spec["pbfs"]], bbox=bbox, workdir=workdir
    )
    dump_graph_binary(graph, Path(spec["out"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())