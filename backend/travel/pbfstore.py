"""本地 OSM PBF 清单：发现 / 定位 / 删除（**纯 stdlib，不联网**）。

**文件名不参与识别**——按 OSM PBF `HeaderBlock.bbox`（地理范围）匹配，故
``sichuan-261006.osm.pbf`` / ``sichuan-latest.osm.pbf`` / 任意异名（放在
``<root>/pbf/**/`` 下）都能被找出来。取代旧逻辑里"按 Geofabrik URL 反推写死路径"
（只认 ``sichuan-latest.osm.pbf``，本地是 ``sichuan-261006.osm.pbf`` 就永远找不到）。

OSM PBF 文件头格式（``osmformat.proto`` / ``fileformat.proto``）：
- 文件 = 重复的 **[4B 大端 BlobHeader 长度] [BlobHeader] [Blob]**；首块 ``type=OSMHeader``；
- ``BlobHeader``: field1=type(string)、field3=datasize(int)；
- ``Blob``: field1=raw(bytes) 或 field3=zlib_data(bytes)（另有 raw_size 等）；
- ``HeaderBlock``: field1=bbox（HeaderBBox，可选）；
- ``HeaderBBox``: left(1)/right(2)/top(3)/bottom(4)，均 **sint64 zigzag** 编码的 nanodegrees。

本模块只读首个 ``OSMHeader`` 块，不解析任何 OSM 要素。
"""

from __future__ import annotations

import struct
from pathlib import Path
from typing import Any

from .tilebuild import _province_from_pbf

# nanodegrees → 度
_NANO = 1e9
# BlobHeader 长度合理上限（正常 ~几十字节；防御性拒绝病态文件）
_MAX_BLOBHEADER = 64 * 1024


# ---------- 极简 protobuf 读取（只处理 varint / length-delimited） ----------

def _read_varint(buf: bytes, off: int) -> tuple[int, int]:
    n = 0
    shift = 0
    while True:
        if off >= len(buf):
            raise ValueError("varint 越界")
        c = buf[off]
        off += 1
        n |= (c & 0x7F) << shift
        if not (c & 0x80):
            return n, off
        shift += 7


def _skip(buf: bytes, off: int, wire: int) -> int:
    """跳过非目标字段（wire type 1/5 = 定长；0 = varint；2 = length-delimited）。"""
    if wire == 0:
        _, off = _read_varint(buf, off)
    elif wire == 1:
        off += 8
    elif wire == 2:
        ln, off = _read_varint(buf, off)
        off += ln
    elif wire == 5:
        off += 4
    else:
        raise ValueError(f"未知 wire type {wire}")
    return off


def _zigzag(v: int) -> int:
    return (v >> 1) ^ -(v & 1)


# ---------- 文件头解析 ----------

def _blob_raw(blob: bytes) -> bytes | None:
    """Blob 消息 → 解压后的字节（raw 或 zlib_data）；都没有 → None。"""
    o = 0
    rawb: bytes | None = None
    zdata: bytes | None = None
    while o < len(blob):
        key, o = _read_varint(blob, o)
        fn, wt = key >> 3, key & 7
        if wt == 2:
            ln, o = _read_varint(blob, o)
            val = blob[o : o + ln]
            o += ln
            if fn == 1:
                rawb = val
            elif fn == 3:
                zdata = val
        else:
            o = _skip(blob, o, wt)
    if rawb is not None:
        return rawb
    if zdata is not None:
        import zlib

        return zlib.decompress(zdata)
    return None


def _parse_bbox(val: bytes) -> tuple[float, float, float, float] | None:
    """HeaderBBox → (s,w,n,e) 度；字段不全 → None。"""
    o = 0
    box: dict[int, float] = {}
    while o < len(val):
        key, o = _read_varint(val, o)
        fn, wt = key >> 3, key & 7
        if wt == 0:
            v, o = _read_varint(val, o)
            box[fn] = _zigzag(v) / _NANO
        else:
            o = _skip(val, o, wt)
    if not all(k in box for k in (1, 2, 3, 4)):
        return None
    left, right, top, bottom = box[1], box[2], box[3], box[4]  # HeaderBBox 字段含义
    return (bottom, left, top, right)  # → (south, west, north, east)


def _header_bbox(raw: bytes) -> tuple[float, float, float, float] | None:
    """HeaderBlock 字节 → bbox（s,w,n,e）；无 bbox 字段 → None。"""
    o = 0
    while o < len(raw):
        key, o = _read_varint(raw, o)
        fn, wt = key >> 3, key & 7
        if wt == 2:
            ln, o = _read_varint(raw, o)
            val = raw[o : o + ln]
            o += ln
            if fn == 1:
                return _parse_bbox(val)
        elif wt == 0:
            _, o = _read_varint(raw, o)
        else:
            o = _skip(raw, o, wt)
    return None


def read_pbf_bbox(path: Path | str) -> tuple[float, float, float, float] | None:
    """读 OSM PBF 首个 ``OSMHeader`` 块的 bbox → **(s,w,n,e)** 度；读不到 → ``None``。

    非 PBF / 空文件 / 无 header bbox / 解析失败 **一律返回 None，不抛**（发现逻辑要能容忍
    目录里的杂文件）。
    """
    try:
        with open(path, "rb") as f:
            head = f.read(4)
            if len(head) < 4:
                return None
            bh_len = struct.unpack(">I", head)[0]
            if bh_len <= 0 or bh_len > _MAX_BLOBHEADER:
                return None
            bh = f.read(bh_len)
            if len(bh) < bh_len:
                return None

            # BlobHeader：取 type(1) 与 datasize(3)
            o = 0
            btype: bytes | None = None
            dsize: int | None = None
            while o < len(bh):
                key, o = _read_varint(bh, o)
                fn, wt = key >> 3, key & 7
                if wt == 2:
                    ln, o = _read_varint(bh, o)
                    val = bh[o : o + ln]
                    o += ln
                    if fn == 1:
                        btype = val
                elif wt == 0:
                    v, o = _read_varint(bh, o)
                    if fn == 3:
                        dsize = v
                else:
                    o = _skip(bh, o, wt)
            if btype != b"OSMHeader" or not dsize:
                return None

            blob = f.read(dsize)
            if len(blob) < dsize:
                return None
            raw = _blob_raw(blob)
            if raw is None:
                return None
            return _header_bbox(raw)
    except Exception:
        # 非 PBF / 杂文件 / zlib 解压失败 / 任何解析异常 → 一律当作"读不出 bbox"
        return None


# ---------- 清单 / 定位 / 删除 ----------

def province_of(path: Path | str) -> str:
    """文件名派生省名（``sichuan-261006.osm.pbf`` → ``sichuan``）。"""
    return _province_from_pbf(Path(path))


def list_local(root: Path | str) -> list[dict[str, Any]]:
    """扫 ``<root>/pbf/**/*.pbf`` → 每条 ``{rel_path, name, province, size_bytes, mtime, bbox}``。"""
    root = Path(root)
    base = root / "pbf"
    out: list[dict[str, Any]] = []
    if not base.exists():
        return out
    for p in sorted(base.rglob("*.pbf")):
        try:
            st = p.stat()
        except OSError:
            continue
        bbox = read_pbf_bbox(p)
        out.append(
            {
                "rel_path": str(p.relative_to(root)),
                "name": p.name,
                "province": province_of(p),
                "size_bytes": st.st_size,
                "mtime": st.st_mtime,
                "bbox": list(bbox) if bbox else None,
            }
        )
    return out


def _contains(outer: tuple[float, float, float, float], inner: tuple[float, float, float, float]) -> bool:
    os_, ow, on_, oe = outer
    s, w, n, e = inner
    return os_ <= s and ow <= w and on_ >= n and oe >= e


def find_for_bbox(root: Path | str, bbox: tuple[float, float, float, float] | None) -> Path | None:
    """按 **header bbox 包含** 选本地 PBF（含者取最小框）；找不到 → ``None``。

    兜底：目录里恰好只有一个 PBF 且它无 header bbox → 选它。**离线，不联网。**
    """
    if bbox is None:
        return None
    query = (float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3]))
    items = list_local(root)
    best: dict[str, Any] | None = None
    best_area: float | None = None
    for item in items:
        b = item.get("bbox")
        if not b:
            continue
        bb = (float(b[0]), float(b[1]), float(b[2]), float(b[3]))
        if not _contains(bb, query):
            continue
        area = (bb[2] - bb[0]) * (bb[3] - bb[1])
        if best is None or best_area is None or area < best_area:
            best, best_area = item, area
    if best is not None:
        return Path(root) / best["rel_path"]
    if len(items) == 1 and not items[0].get("bbox"):
        return Path(root) / items[0]["rel_path"]
    return None


def list_intersecting(
    root: Path | str,
    bbox: tuple[float, float, float, float] | None,
    slack_deg: float = 0.05,
) -> list[Path]:
    """所有 header bbox 与查询框**相交**的本地 PBF（大面积在前）。

    比 ``find_for_bbox``（要求单块包含）宽——跨省走廊没有单块包含时会命中多块，
    交给 osmium 合并。``slack_deg`` 给边界一点余量，避免"擦边"漏块。**离线，不联网。**
    """
    if bbox is None:
        return []
    s, w, n, e = (float(x) for x in bbox)
    found: list[tuple[float, Path]] = []
    for item in list_local(root):
        b = item.get("bbox")
        if not b:
            continue
        bs, bw, bn, be = (float(x) for x in b)
        if bs <= n + slack_deg and bn >= s - slack_deg and bw <= e + slack_deg and be >= w - slack_deg:
            found.append(((bn - bs) * (be - bw), Path(root) / item["rel_path"]))
    found.sort(key=lambda t: -t[0])
    return [p for _a, p in found]


def covers(root: Path | str, bbox: tuple[float, float, float, float] | None) -> list[Path]:
    """覆盖查询框所需的本地 PBF 集合。

    单块包含 → 该块（同 ``find_for_bbox`` 语义）；否则返回**所有相交块**（跨省场景，
    由 osmium 合并）；无覆盖 → ``[]``。**离线，不联网。**
    """
    one = find_for_bbox(root, bbox)
    if one is not None:
        return [one]
    return list_intersecting(root, bbox)


def delete(root: Path | str, rel_path: str) -> None:
    """删除数据根内单个 ``.pbf``；越界/非 PBF/不存在 → ``ValueError``。"""
    root_p = Path(root).resolve()
    p = (root_p / rel_path).resolve()
    if p == root_p or not p.is_relative_to(root_p):
        raise ValueError("路径越界")
    if p.suffix != ".pbf" or not p.is_file():
        raise ValueError(f"非法 PBF 路径: {rel_path}")
    p.unlink()
    # 顺带清理清空后的空目录（失败忽略）
    parent = p.parent
    while parent != root_p and parent.is_relative_to(root_p):
        try:
            parent.rmdir()
        except OSError:
            break
        parent = parent.parent