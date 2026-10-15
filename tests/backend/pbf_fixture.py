"""测试用最小 OSM PBF 构造器（只需一个带 bbox 的 OSMHeader 块，够 ``pbfstore.read_pbf_bbox`` 解析）。

手搓 protobuf（varint + length-delimited），不依赖任何 osm 库：
文件 = [4B 大端 BlobHeader 长度] [BlobHeader] [Blob]；Blob.raw = HeaderBlock；HeaderBlock.bbox = HeaderBBox。
"""

from __future__ import annotations

import struct
from pathlib import Path


def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _zz(v: int) -> int:
    """zigzag 编码（sint64）。"""
    return (v << 1) if v >= 0 else ((-v << 1) - 1)


def _varint_field(num: int, val: int) -> bytes:
    return _varint((num << 3) | 0) + _varint(val)


def _bytes_field(num: int, data: bytes) -> bytes:
    return _varint((num << 3) | 2) + _varint(len(data)) + data


def mk_osm_pbf(path: Path | str, bbox: tuple[float, float, float, float], raw: bool = False) -> Path:
    """写一个最小 OSM PBF 到 ``path``，HeaderBlock.bbox = **(s,w,n,e)** 度；返回该路径。

    ``raw=False`` 时 Blob 用 zlib 压缩（仿真实 Geofabrik 文件）；``raw=True`` 用未压缩 raw。
    """
    s, w, n, e = bbox
    # HeaderBBox: 1=left(lon min)、2=right(lon max)、3=top(lat max)、4=bottom(lat min)
    hb = (
        _varint_field(1, _zz(int(w * 1e9)))
        + _varint_field(2, _zz(int(e * 1e9)))
        + _varint_field(3, _zz(int(n * 1e9)))
        + _varint_field(4, _zz(int(s * 1e9)))
    )
    header_block = _bytes_field(1, hb)  # HeaderBlock.bbox

    if raw:
        blob = _bytes_field(1, header_block) + _varint_field(2, len(header_block))
    else:
        import zlib

        z = zlib.compress(header_block)
        blob = _varint_field(2, len(header_block)) + _bytes_field(3, z)

    blob_header = _bytes_field(1, b"OSMHeader") + _varint_field(3, len(blob))

    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(struct.pack(">I", len(blob_header)) + blob_header + blob)
    return p