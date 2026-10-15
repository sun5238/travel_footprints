"""区域底图 manifest：持久低档存档清单 ``regions/index.json`` 的读写。

仿 ``routing.save_pack``/``load_pack`` 的「读写分离」：写函数返回 ``Path``、读函数损坏时
返回 ``[]``（不抛，让底图优雅降级）。写走 ``tmp`` + ``os.replace`` 原子替换——路由器/并集
读到的永远是完整 JSON，绝不读到半成品。

**只登记持久低档**（省 ``regions/<province>_low.pmtiles``）；高档网格格是会话临时产物，
放 ``tmp/tiles_hi/``，由 ``tileserver`` 扫目录 + 读 pmtiles header 现取，不进本清单。

bbox 口径统一 **(s, w, n, e)**（与 ``RegionSpec.bbox`` / ``city_bbox`` 一致）。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

MANIFEST_VERSION = 1


def manifest_path(root: Path) -> Path:
    """清单文件路径：``<root>/regions/index.json``。"""
    return Path(root) / "regions" / "index.json"


def load_manifest(root: Path) -> list[dict[str, Any]]:
    """读持久低档清单；缺失 / 损坏 / 结构异常 / 版本不符 → ``[]``（不抛）。"""
    path = manifest_path(root)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(raw, dict) or raw.get("version") != MANIFEST_VERSION:
        return []
    regions = raw.get("regions")
    if not isinstance(regions, list):
        return []
    return [r for r in regions if isinstance(r, dict)]


def _write_manifest(root: Path, regions: list[dict[str, Any]]) -> Path:
    """整表原子写回（``tmp`` + ``os.replace``）。"""
    path = manifest_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        {"version": MANIFEST_VERSION, "regions": regions}, ensure_ascii=False, indent=2
    )
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, path)
    return path


def upsert_region(root: Path, entry: dict[str, Any]) -> Path:
    """按 ``entry["id"]`` 覆盖 / 追加一条低档存档，原子写回，返回清单路径。"""
    rid = entry.get("id")
    if not rid:
        raise ValueError("region entry 缺 id")
    regions = [r for r in load_manifest(root) if r.get("id") != rid]
    regions.append(entry)
    return _write_manifest(root, regions)


def remove_region(root: Path, city_id: str) -> Path:
    """删除指定 id 的低档存档条目（不存在即无操作），原子写回。"""
    regions = [r for r in load_manifest(root) if r.get("id") != city_id]
    return _write_manifest(root, regions)