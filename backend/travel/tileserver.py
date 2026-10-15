"""本地 PMTiles v3 读取器 + **多区域并集路由** → 矢量瓦片端点（绕开浏览器 pmtiles 协议）。

MapLibre 端 source 用 ``type:"vector"`` + ``tiles:["/api/tiles/{z}/{x}/{y}"]``，由本模块按
**并集**解出单张 MVT：低档持久（省 ``regions/<province>_low.pmtiles``，manifest 登记）+ 高档
临时（``tmp/tiles_hi/<cell>.pmtiles``，扫目录现取）+ legacy 单档（``tiles/region.pmtiles``）。
取不到 = 该处无覆盖（MapLibre 视为空层，不影响底图）。

目录格式严格对齐 vendored ``frontend/vendor/pmtiles.js`` 的 ``deserializeIndex``：
- 条目数 → delta 编码的 tile id（累加得绝对 id）→ run length（0 = leaf 目录）
  → length → offset（存 offset+1，遇 0 继承上一条 offset+length）。
- Tile id 是希尔伯特曲线序（``zxy_to_tileid``），不是朴素 ``(1<<z)-1+x+y<<z``。
- 叶子目录递归查找（tilemaker 大包会有 leaf 目录）。

header 解析（PMTiles v3，前 127B；偏移对照 ``pmtiles/tile.py`` ``deserialize_header``）：
``clustered@96 u8`` / ``internal_compression@97`` / ``tile_compression@98`` / ``tile_type@99`` /
``min_zoom@100`` / ``max_zoom@101`` / ``min_lon_e7@102`` / ``min_lat_e7@106`` / ``max_lon_e7@110`` /
``max_lat_e7@114``（int32 小端 e7）。手写读取器只验证过 tilemaker 的**非 clustered**输出，
``clustered==1`` 直接拒（避免静默错读）。
"""

from __future__ import annotations

import math
import mmap
import os
import shutil
import struct
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any

from .tilemanifest import load_manifest, manifest_path

_LONG = "=Q"
_INT = "=i"
_HEADER_LEN = 127
_E7 = 10_000_000.0

# 会话内高档临时目录（相对数据根）
_TEMP_REL = ("tmp", "tiles_hi")
# 会话内临时档软上限（字节，默认 1GB；可用环境变量覆盖）
_TEMP_CAP_DEFAULT = 1 << 30
# 同一时刻最多持有的 pmtiles mmap/reader 数
_READER_CAP = 8


# ---------- 基础解码 ----------

def _varint(data: bytes, off: int) -> tuple[int, int]:
    n = 0
    shift = 0
    while True:
        c = data[off]
        off += 1
        n |= (c & 0x7F) << shift
        if not (c & 0x80):
            break
        shift += 7
    return n, off


def _decompress(data: bytes, compression: int) -> bytes:
    # magic 优先：这份包里 header 枚举与 gzip 魔数对齐一致。
    if data[:2] == b"\x1f\x8b":
        import gzip

        return gzip.decompress(data)
    # 压缩枚举对齐 vendored pmtiles.js：2=Gzip、3=Brotli、1=None。
    if compression == 2:  # gzip
        import gzip

        return gzip.decompress(data)
    if compression == 3:  # brotli
        import brotli

        return brotli.decompress(data)
    return data  # 1=None（未压缩）或未知


def _rotate(n: int, xy: tuple[int, int], rx: int, ry: int) -> tuple[int, int]:
    """对齐 pmtiles.js 的 Fe(s,a,o,f,h)：h!=0→不变；h==0 且 f!=0→镜像各轴并交换；h==0 且 f==0→交换。"""
    x, y = xy
    if ry:
        return (x, y)
    if rx:
        return (n - 1 - y, n - 1 - x)
    return (y, x)


def zxy_to_tileid(z: int, x: int, y: int) -> int:
    """pmtiles 希尔伯特 tile id（对齐 pmtiles.js zxyToTileId；用于非 clustered 寻址）。"""
    n2 = (1 << z) * (1 << z)
    tid = (n2 - 1) // 3
    a, o = x, y
    s = 1 << (z - 1) if z else 0
    while s > 0:
        f = a & s
        h = o & s
        tid += ((3 * f) ^ h) * s
        a, o = _rotate(s, (a, o), 1 if f else 0, 1 if h else 0)
        s >>= 1
    return tid


# ---------- 坐标 / 边界 ----------

def _tile2lon(x: int, z: int) -> float:
    return x / (1 << z) * 360.0 - 180.0


def _tile2lat(y: int, z: int) -> float:
    n = math.pi - 2.0 * math.pi * y / (1 << z)
    return math.degrees(math.atan(math.sinh(n)))


def tile_bounds(z: int, x: int, y: int) -> tuple[float, float, float, float]:
    """瓦片 (z,x,y) → WGS84 框 **(s, w, n, e)**（north 是 tile 上边 = y）。"""
    return (_tile2lat(y + 1, z), _tile2lon(x, z), _tile2lat(y, z), _tile2lon(x + 1, z))


def _bbox_area(bbox: tuple[float, float, float, float]) -> float:
    s, w, n, e = bbox
    return max(0.0, n - s) * max(0.0, e - w)


def _bbox_overlap(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> bool:
    """(s,w,n,e) 框相交判定（闭区间，边界相触算相交）。"""
    a_s, a_w, a_n, a_e = a
    b_s, b_w, b_n, b_e = b
    return not (a_s > b_n or a_n < b_s or a_w > b_e or a_e < b_w)


# ---------- header ----------

def read_header(path: Path) -> dict[str, Any]:
    """只读 PMTiles v3 前 127B，解析 clustered/压缩/zoom/bounds（不建 reader）。

    供 manifest 合成 / 测试用；非法文件抛 ``ValueError``、不可读抛 ``OSError``。
    """
    path = Path(path)
    try:
        b = path.read_bytes()[: _HEADER_LEN]
    except OSError:
        raise
    if len(b) < _HEADER_LEN or b[:7] != b"PMTiles" or b[7] != 3:
        raise ValueError(f"非 PMTiles v3: {path}")

    def u64(o: int) -> int:
        return struct.unpack_from(_LONG, b, o)[0]

    def i32(o: int) -> int:
        return struct.unpack_from(_INT, b, o)[0]

    bounds = (
        i32(106) / _E7,  # south
        i32(102) / _E7,  # west
        i32(114) / _E7,  # north
        i32(110) / _E7,  # east
    )
    return {
        "clustered": b[96] == 0x1,
        "internal_compression": b[97],
        "tile_compression": b[98],
        "tile_type": b[99],
        "minzoom": b[100],
        "maxzoom": b[101],
        "bounds": bounds,
        "root_offset": u64(8),
        "root_len": u64(16),
        "leaf_offset": u64(40),
        "leaf_len": u64(48),
        "tile_data_offset": u64(56),
    }


# ---------- reader ----------

class PmtilesReader:
    """打开一份 .pmtiles（mmap），按 (z,x,y) 取 MVT 瓦片字节。"""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        h = read_header(self.path)  # 非法/不可读在此抛
        if h["clustered"]:
            raise ValueError(
                f"clustered pmtiles 不受支持（手写读取器仅验证过 tilemaker 非 clustered 输出）: {path}"
            )
        self.bounds: tuple[float, float, float, float] = h["bounds"]
        self.minzoom, self.maxzoom = h["minzoom"], h["maxzoom"]
        self.root_off, self.root_len = h["root_offset"], h["root_len"]
        self.leaf_off, self.leaf_len = h["leaf_offset"], h["leaf_len"]
        self.tile_data_off = h["tile_data_offset"]
        self.internal_compression = h["internal_compression"]
        self.tile_compression = h["tile_compression"]
        self._f = open(self.path, "rb")
        try:
            self._mm = mmap.mmap(self._f.fileno(), 0, access=mmap.ACCESS_READ)
        except ValueError:
            self._f.close()
            raise ValueError(f"空 pmtiles 文件: {path}")
        self._root = self._dir(self.root_off, self.root_len)

    def close(self) -> None:
        mm = getattr(self, "_mm", None)
        if mm is not None:
            try:
                mm.close()
            except (BufferError, ValueError):
                pass
            self._mm = None  # type: ignore[assignment]
        f = getattr(self, "_f", None)
        if f is not None and not f.closed:
            f.close()

    def __enter__(self) -> "PmtilesReader":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _dir(self, section_off: int, length: int) -> list[dict[str, Any]]:
        raw = self._mm[section_off : section_off + length]
        buf = _decompress(raw, self.internal_compression)
        o = 0
        n, o = _varint(buf, o)  # 条目数（列式：先总数，再逐列）

        ids: list[int] = []
        acc = 0
        for _ in range(n):
            d, o = _varint(buf, o)
            acc += d
            ids.append(acc)
        runs: list[int] = []
        for _ in range(n):
            v, o = _varint(buf, o)
            runs.append(v)  # 0 = leaf 目录条目
        lens: list[int] = []
        for _ in range(n):
            v, o = _varint(buf, o)
            lens.append(v)
        offs: list[int] = []
        for i in range(n):
            v, o = _varint(buf, o)
            offs.append(offs[i - 1] + lens[i - 1] if (v == 0 and i > 0) else v - 1)

        return [
            {"id": ids[i], "run": runs[i], "length": lens[i], "offset": offs[i]}
            for i in range(n)
        ]

    def _entry_for(self, entries: list[dict[str, Any]], tile_id: int) -> dict[str, Any] | None:
        """对齐 pmtiles.js findTile：二分；命中 id 即返回，或落在上一条 id 的 run 区间内。"""
        lo, hi = 0, len(entries) - 1
        while lo <= hi:
            mid = (lo + hi) // 2
            e = entries[mid]
            if tile_id > e["id"]:
                lo = mid + 1
            elif tile_id < e["id"]:
                hi = mid - 1
            else:
                return e
        if hi >= 0:
            e = entries[hi]
            if e["run"] == 0 or tile_id - e["id"] < e["run"]:
                return e
        return None

    def tile(self, z: int, x: int, y: int) -> bytes | None:
        """返回 MVT 瓦片字节（解压后）或 None（无该瓦片）。"""
        if z < 0 or x < 0 or y < 0:
            return None
        tile_id = zxy_to_tileid(z, x, y)
        e = self._entry_for(self._root, tile_id)
        if e is None:
            return None
        if e["run"] == 0:
            # leaf 目录条目：offset 相对 leaf 段，length 为叶子字节长
            leaf = self._dir(self.leaf_off + e["offset"], e["length"])
            e = self._entry_for(leaf, tile_id)
            if e is None or e["run"] == 0:
                return None
        start = self.tile_data_off + e["offset"]
        raw = self._mm[start : start + e["length"]]
        return _decompress(raw, self.tile_compression)


# ---------- reader LRU 缓存 ----------

_READER_LOCK = threading.Lock()
_READERS: "OrderedDict[str, PmtilesReader]" = OrderedDict()


def get_reader(path: Path) -> PmtilesReader | None:
    """按路径 + mtime 取（缓存）reader；文件缺失/非法 → None。LRU 上限 ``_READER_CAP``。"""
    path = Path(path)
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    key = str(path.resolve())
    with _READER_LOCK:
        r = _READERS.get(key)
        if r is not None and getattr(r, "_mtime", None) == mtime:
            _READERS.move_to_end(key)
            return r
        if r is not None:
            _READERS.pop(key, None)
            r.close()
        try:
            nr = PmtilesReader(path)
        except (OSError, ValueError):
            return None
        nr._mtime = mtime  # type: ignore[attr-defined]
        _READERS[key] = nr
        while len(_READERS) > _READER_CAP:
            _, old = _READERS.popitem(last=False)
            old.close()
        return nr


# ---------- 多区域并集路由 ----------

class TileRouter:
    """低档 manifest + 高档 ``tmp/tiles_hi`` + legacy 单档的并集路由。

    候选按 bbox 面积**升序**（小框优先），逐个试、**首个非空返回**——城市档盖省低档时
    优先命中更细的城市档，城市档空则落到省低档。**不拼接**。
    """

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self._manifest_mtime: float | None = None
        self._legacy_mtime: float | None = None
        self._temp_mtime: float | None = None
        self._archives: list[dict[str, Any]] = []
        self._reload()

    @property
    def temp_dir(self) -> Path:
        return self.root.joinpath(*_TEMP_REL)

    def _stat_mtime(self, path: Path) -> float | None:
        try:
            return path.stat().st_mtime
        except OSError:
            return None

    def _maybe_reload(self) -> None:
        # 除 manifest / legacy 外，还要盯**临时高档目录**本身——新切的 0.5° 格只在
        # tmp/tiles_hi/ 里增删（不改 manifest），目录 mtime 会随之变化；否则刚切好的
        # 高档瓦片要等下次 manifest 变动（或重启）才被路由看见。
        cur = (
            self._stat_mtime(manifest_path(self.root)),
            self._stat_mtime(self.root / "tiles" / "region.pmtiles"),
            self._stat_mtime(self.temp_dir),
        )
        if cur != (self._manifest_mtime, self._legacy_mtime, self._temp_mtime):
            self._reload()

    def _reload(self) -> None:
        self._manifest_mtime = self._stat_mtime(manifest_path(self.root))
        self._legacy_mtime = self._stat_mtime(self.root / "tiles" / "region.pmtiles")
        self._temp_mtime = self._stat_mtime(self.temp_dir)
        archives: list[dict[str, Any]] = []

        # 1) 持久低档（manifest 登记）
        for e in load_manifest(self.root):
            p = self.root / str(e.get("path", ""))
            if not p.exists():
                continue
            bbox = e.get("bbox")
            minzoom, maxzoom = e.get("minzoom"), e.get("maxzoom")
            if not bbox or minzoom is None or maxzoom is None:
                try:
                    h = read_header(p)
                except (OSError, ValueError):
                    continue
                bbox = bbox or list(h["bounds"])
                minzoom = h["minzoom"] if minzoom is None else minzoom
                maxzoom = h["maxzoom"] if maxzoom is None else maxzoom
            archives.append({
                "id": str(e.get("id", p.stem)),
                "label": str(e.get("label", "")),
                "kind": "persistent",
                "path": p,
                "bbox": tuple(float(v) for v in bbox),
                "minzoom": int(minzoom),
                "maxzoom": int(maxzoom),
                "profile": e.get("profile"),
            })

        # 2) 会话临时高档（扫目录 + 读 header，不入 manifest）
        td = self.temp_dir
        if td.exists():
            for p in sorted(td.glob("*.pmtiles")):
                try:
                    h = read_header(p)
                except (OSError, ValueError):
                    continue
                if h["clustered"]:
                    continue
                archives.append({
                    "id": p.stem,
                    "label": p.stem,
                    "kind": "temp",
                    "path": p,
                    "bbox": h["bounds"],
                    "minzoom": h["minzoom"],
                    "maxzoom": h["maxzoom"],
                    "profile": None,
                })

        # 3) legacy 单档 tiles/region.pmtiles（向后兼容旧布局）
        lp = self.root / "tiles" / "region.pmtiles"
        if lp.exists():
            try:
                h = read_header(lp)
            except (OSError, ValueError):
                h = None
            if h is not None and not h["clustered"]:
                archives.append({
                    "id": "legacy",
                    "label": "legacy",
                    "kind": "legacy",
                    "path": lp,
                    "bbox": h["bounds"],
                    "minzoom": h["minzoom"],
                    "maxzoom": h["maxzoom"],
                    "profile": None,
                })

        archives.sort(key=lambda a: _bbox_area(a["bbox"]))
        self._archives = archives

    def archives(self) -> list[dict[str, Any]]:
        self._maybe_reload()
        return list(self._archives)

    def tile(self, z: int, x: int, y: int) -> bytes | None:
        """并集取单张 MVT；越界/无覆盖 → None。"""
        if z < 0:
            return None
        n = 1 << z
        if not (0 <= x < n and 0 <= y < n):
            return None
        self._maybe_reload()
        tb = tile_bounds(z, x, y)
        for a in self._archives:
            if not (a["minzoom"] <= z <= a["maxzoom"]):
                continue
            if not _bbox_overlap(a["bbox"], tb):
                continue
            reader = get_reader(a["path"])
            if reader is None:
                continue
            data = reader.tile(z, x, y)
            if data:
                return data
        return None

    def union_bounds(self) -> tuple[float, float, float, float] | None:
        self._maybe_reload()
        if not self._archives:
            return None
        s = min(a["bbox"][0] for a in self._archives)
        w = min(a["bbox"][1] for a in self._archives)
        n = max(a["bbox"][2] for a in self._archives)
        e = max(a["bbox"][3] for a in self._archives)
        return (s, w, n, e)

    def coverage(self) -> dict[str, Any]:
        """供 ``/api/tiles/coverage``：列持久低档 + 当前会话临时高档 + bounds。"""
        self._maybe_reload()
        regions = []
        for a in self._archives:
            try:
                size = a["path"].stat().st_size
            except OSError:
                size = 0
            regions.append({
                "id": a["id"],
                "label": a.get("label", ""),
                "kind": a["kind"],
                "bbox": list(a["bbox"]),
                "minzoom": a["minzoom"],
                "maxzoom": a["maxzoom"],
                "profile": a.get("profile"),
                "size_bytes": size,
            })
        ub = self.union_bounds()
        return {"regions": regions, "bounds": list(ub) if ub else None}


# ---------- 模块级 wrapper（按 root 缓存） ----------

_ROUTER_LOCK = threading.Lock()
_ROUTERS: dict[str, TileRouter] = {}


def router_for(root: Path) -> TileRouter:
    """按数据根取（缓存）路由器；manifest/legacy mtime 由路由器自身按请求 stat。"""
    key = str(Path(root).resolve())
    with _ROUTER_LOCK:
        r = _ROUTERS.get(key)
        if r is None:
            r = TileRouter(root)
            _ROUTERS[key] = r
        return r


def read_tile(data_root: Path, z: int, x: int, y: int) -> bytes | None:
    """按数据根从**并集**取单张 MVT 瓦片；无覆盖/不可读 → None。"""
    try:
        return router_for(data_root).tile(z, x, y)
    except Exception:
        return None


def read_coverage(data_root: Path) -> dict[str, Any]:
    """按数据根的并集覆盖信息（恒返回结构体，异常 → 空）。"""
    try:
        return router_for(data_root).coverage()
    except Exception:
        return {"regions": [], "bounds": None}


# ---------- 会话内临时档生命周期 ----------

_TEMP_LOCK = threading.Lock()
_TEMP_LAST_USED: dict[str, float] = {}


def record_temp_use(cell: str) -> None:
    """记一格「刚被用到」（当前视口/在途目标），用于 LRU 驱逐时保护。"""
    with _TEMP_LOCK:
        _TEMP_LAST_USED[cell] = time.monotonic()


def clear_temp_tiles(root: Path) -> None:
    """清空会话临时高档目录 ``tmp/tiles_hi/``（启动 + 退出各调一次）。"""
    d = Path(root).joinpath(*_TEMP_REL)
    if d.exists():
        shutil.rmtree(d, ignore_errors=True)
    with _TEMP_LOCK:
        _TEMP_LAST_USED.clear()


def enforce_temp_cap(
    root: Path,
    max_bytes: int | None = None,
    keep_cells: tuple[str, ...] | set[str] = (),
) -> None:
    """临时目录超软上限 → 按会话内 LRU（最久未用先删）驱逐，``keep_cells`` 不驱逐。"""
    d = Path(root).joinpath(*_TEMP_REL)
    if not d.exists():
        return
    if max_bytes is None:
        max_bytes = int(os.environ.get("TILES_HI_MAX_BYTES", _TEMP_CAP_DEFAULT))
    files: list[tuple[Path, int]] = []
    for p in d.glob("*.pmtiles"):
        try:
            files.append((p, p.stat().st_size))
        except OSError:
            continue
    total = sum(s for _, s in files)
    if total <= max_bytes:
        return
    keep = set(keep_cells)
    with _TEMP_LOCK:
        files.sort(key=lambda ps: _TEMP_LAST_USED.get(ps[0].stem, 0.0))  # 最久未用在前
    for p, s in files:
        if total <= max_bytes:
            break
        if p.stem in keep:
            continue
        try:
            p.unlink()
        except OSError:
            continue
        total -= s
        with _TEMP_LOCK:
            _TEMP_LAST_USED.pop(p.stem, None)


def _selftest_center() -> None:
    """自检：成都中心 z0-14 覆盖 + 取中心 z8 瓦片解压出 MVT。"""
    reader = PmtilesReader(Path("travel_data/tiles/region.pmtiles"))
    try:
        clat, clon = 30.67, 104.07
        ok = []
        for z in range(0, 15):
            nz = 2**z
            x = int((clon + 180) / 360 * nz)
            y = int((1 - math.asinh(math.tan(math.radians(clat))) / math.pi) / 2 * nz)
            data = reader.tile(z, x, y)
            ok.append(1 if data else 0)
            print(f"  z{z} ({x},{y}): {'有' if data else '无'} len={len(data) if data else 0}")
        print(f"成都中心 z0-14 覆盖 {sum(ok)}/15")
        print(f"header bounds={reader.bounds} zoom={reader.minzoom}-{reader.maxzoom}")
    finally:
        reader.close()


if __name__ == "__main__":
    import sys

    if "--coverage" in sys.argv:
        _selftest_center()
    else:
        print("用法: PYTHON=python3.12 python3.12 -m travel.tileserver --coverage  自检中心瓦片覆盖")