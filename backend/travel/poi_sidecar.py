"""POI 侧车：本地 OSM PBF → 风景 / 负面地物（面·线·点）+ 网格索引。

用途：骑行路线质量评分（``quality.py``）的维度③风景与环境。
（不抽「沿途补给/设施」——OSM 的 amenity/shop POI 国内覆盖差、无参考价值。）

- **构建**（``build_sidecar``）：pyrosm 只在函数内惰性导入（构建时依赖，运行期不加载）。
  按两组过滤（风景 / 负面）从 PBF 抽要素，几何简化——面只取**外环**（多边形
  外环 / Multi* 取最大那个），线取坐标点串，点取经纬；输出一份小 JSON 到
  ``<数据根>/regions/<id>/poi.json``。
- **运行期**（``PoiSidecar``）：纯 stdlib 读 JSON + 网格查询，不 import pyrosm/numpy。
  只负责「取附近要素」，点在面内 / 距离判定交给 ``quality.py``。

网格：cell_deg 见 ``DEFAULT_CELL_DEG``（≈5.5km），要素按其 bbox 覆盖的所有格登记；
查询时并集格内索引 + 去重。
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Iterable, Mapping

DEFAULT_CELL_DEG = 0.05  # 网格边长（度）；≈5.5km，配 ~100m 邻近查询足够

# 值 → 归一类别（coarse cat）。键是 (OSM key, value)。
_SCENERY_AREA = {
    ("leisure", "park"): "park", ("leisure", "nature_reserve"): "nature_reserve",
    ("leisure", "garden"): "garden",
    ("landuse", "forest"): "forest", ("landuse", "grass"): "grass", ("landuse", "meadow"): "meadow",
    ("natural", "water"): "water", ("natural", "wood"): "wood", ("natural", "scrub"): "scrub",
    ("natural", "grassland"): "grassland",
    ("boundary", "protected_area"): "protected_area",
}
_SCENERY_POINT = {
    ("tourism", "viewpoint"): "viewpoint", ("tourism", "attraction"): "attraction",
    ("natural", "peak"): "peak",
}
_SCENERY_LINE = {
    ("waterway", "river"): "river", ("waterway", "canal"): "canal", ("waterway", "stream"): "stream",
}
_NEGATIVE = {
    ("landuse", "industrial"): "industrial", ("landuse", "quarry"): "quarry",
    ("landuse", "landfill"): "landfill",
}

# 两组过滤（pyrosm custom_filter：key → 取值列表）。
# 注：不抽「沿途补给/设施」——OSM 的 amenity/shop POI 在国内覆盖远不如高德/百度，
# 无实际参考价值，故评分不设该维度。
_SCENERY_FILTER: dict[str, list[str]] = {
    "leisure": ["park", "nature_reserve", "garden"],
    "landuse": ["forest", "grass", "meadow"],
    "natural": ["water", "wood", "scrub", "grassland", "peak"],
    "boundary": ["protected_area"],
    "tourism": ["viewpoint", "attraction"],
    "waterway": ["river", "canal", "stream"],
}
_NEGATIVE_FILTER: dict[str, list[str]] = {
    "landuse": ["industrial", "quarry", "landfill"],
    "amenity": ["waste_basket", "waste_disposal", "waste_transfer_station", "recycling"],
}
_ALL_TAG_KEYS = ["leisure", "landuse", "natural", "boundary", "tourism", "waterway",
                 "amenity", "historic"]


def _norm(v: Any) -> str | None:
    """标签值 → 小写去空白串；空/NaN/None → None。"""
    if v is None:
        return None
    if isinstance(v, float) and v != v:
        return None
    s = str(v).strip().lower()
    return s or None


def classify(tags: Mapping[str, Any]) -> tuple[str, str] | None:
    """要素标签 → ``(group, cat)``；无关 → None。

    group ∈ ``negative`` / ``scenery``。负面优先（工业区不该被当风景）。
    """
    norm = {k: _norm(v) for k, v in tags.items()}
    for (k, v), cat in _NEGATIVE.items():
        if norm.get(k) == v:
            return ("negative", cat)
    amenity = norm.get("amenity") or ""
    if amenity.startswith("waste") or amenity == "recycling":
        return ("negative", "waste")
    for (k, v), cat in _SCENERY_POINT.items():
        if norm.get(k) == v:
            return ("scenery", cat)
    for (k, v), cat in _SCENERY_LINE.items():
        if norm.get(k) == v:
            return ("scenery", cat)
    for (k, v), cat in _SCENERY_AREA.items():
        if norm.get(k) == v:
            return ("scenery", cat)
    if norm.get("historic"):
        return ("scenery", "historic")
    return None


# ---------- 几何 → 紧凑坐标 ----------

def _ring(coords: Iterable[Any]) -> list[list[float]]:
    return [[round(float(x), 6), round(float(y), 6)] for x, y in coords]


def geom_feature(geom: Any) -> tuple[str, list] | None:
    """shapely 几何 → ``(kind, coords)``；kind ∈ point/line/area。

    面只取外环；Multi* 取最大那个成员（忽略内环/次要环，够评分用）。
    """
    gt = geom.geom_type
    if gt == "Point":
        return "point", [round(float(geom.x), 6), round(float(geom.y), 6)]
    if gt == "LineString":
        return "line", _ring(geom.coords)
    if gt == "MultiLineString":
        if not len(geom.geoms):
            return None
        return "line", _ring(max(geom.geoms, key=lambda g: g.length).coords)
    if gt == "Polygon":
        return "area", _ring(geom.exterior.coords)
    if gt == "MultiPolygon":
        if not len(geom.geoms):
            return None
        return "area", _ring(max(geom.geoms, key=lambda g: g.area).exterior.coords)
    return None


# ---------- 网格索引（纯函数，可测） ----------

def _cell_key(lng: float, lat: float, cell_deg: float) -> str:
    cx = math.floor(lng / cell_deg) * cell_deg
    cy = math.floor(lat / cell_deg) * cell_deg
    return f"{cx:.4f},{cy:.4f}"


def _coords_bbox(coords: list, kind: str) -> tuple[float, float, float, float]:
    if kind == "point":
        lng, lat = coords
        return lng, lat, lng, lat
    lngs = [c[0] for c in coords]
    lats = [c[1] for c in coords]
    return min(lngs), min(lats), max(lngs), max(lats)


def build_grid(features: list[dict], cell_deg: float = DEFAULT_CELL_DEG) -> dict[str, list[int]]:
    """要素列表 → ``{cellKey: [featureIndex, ...]}``（要素入所有其 bbox 覆盖的格）。"""
    grid: dict[str, list[int]] = {}
    for i, f in enumerate(features):
        w, s, e, n = _coords_bbox(f["c"], f["k"])
        x0, x1 = math.floor(w / cell_deg), math.floor(e / cell_deg)
        y0, y1 = math.floor(s / cell_deg), math.floor(n / cell_deg)
        for cx in range(x0, x1 + 1):
            for cy in range(y0, y1 + 1):
                key = f"{cx * cell_deg:.4f},{cy * cell_deg:.4f}"
                grid.setdefault(key, []).append(i)
    return grid


# ---------- 构建（pyrosm，构建时） ----------

def build_sidecar(
    pbf: Path,
    out: Path,
    bbox: tuple[float, float, float, float] | None = None,
    cell_deg: float = DEFAULT_CELL_DEG,
) -> Path:
    """从本地 PBF 抽风景/补给/负面要素，写 ``out``（JSON）。

    ``bbox=(south, west, north, east)``（**项目统一口径**，同 ``city_bbox``/``tilemanifest``）；
    内部转 pyrosm 的 ``(minlon, minlat, maxlon, maxlat)``。三组过滤各扫一遍 PBF。
    """
    try:
        import pyrosm  # type: ignore[import-not-found]  # 构建时依赖，惰性导入
    except ImportError as exc:
        raise ValueError(
            "构建 POI 侧车需要 pyrosm（构建时依赖）："
            "pip install --target .pylibs -r backend/requirements-build.txt"
        ) from exc

    py_bbox = (bbox[1], bbox[0], bbox[3], bbox[2]) if bbox else None  # (s,w,n,e) → (w,s,e,n)
    osm = pyrosm.OSM(str(pbf), bounding_box=list(py_bbox) if py_bbox else None, keep_metadata=False)
    features: list[dict] = []
    seen: set[tuple] = set()
    for flt in (_SCENERY_FILTER, _NEGATIVE_FILTER):
        gdf = osm.get_data_by_custom_criteria(
            custom_filter=flt,
            filter_type="keep",
            tags_as_columns=_ALL_TAG_KEYS,
            keep_nodes=True, keep_ways=True, keep_relations=True,
        )
        if gdf is None or not len(gdf):
            continue
        has = [c for c in _ALL_TAG_KEYS if c in gdf.columns]
        for _, row in gdf.iterrows():
            tags = {c: row.get(c) for c in has if row.get(c) is not None}
            got = classify(tags)
            if got is None:
                continue
            group, cat = got
            gf = geom_feature(row["geometry"])
            if gf is None:
                continue
            kind, coords = gf
            # 去重键：同类别同类型同起点（要素可能被多组过滤重复命中）
            if kind == "point":
                anchor = (round(float(coords[0]), 6), round(float(coords[1]), 6))
            else:
                anchor = (round(float(coords[0][0]), 6), round(float(coords[0][1]), 6))
            key = (cat, kind, anchor)
            if key in seen:
                continue
            seen.add(key)
            features.append({"g": group, "cat": cat, "k": kind, "c": coords})

    data = {
        "v": 1,
        "bbox": list(bbox) if bbox else None,
        "cell_deg": cell_deg,
        "grid": build_grid(features, cell_deg),
        "features": features,
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    return out


# ---------- 运行期读取（纯 stdlib） ----------

class PoiSidecar:
    """POI 侧车运行期读取器：网格邻近查询，不依赖 pyrosm/numpy。"""

    def __init__(self, data: dict[str, Any]):
        self.bbox: tuple[float, float, float, float] | None = (
            tuple(data["bbox"]) if data.get("bbox") else None  # type: ignore[assignment]
        )
        self.cell_deg: float = float(data.get("cell_deg") or DEFAULT_CELL_DEG)
        self.grid: dict[str, list[int]] = data.get("grid") or {}
        self.features: list[dict] = data.get("features") or []

    @classmethod
    def load(cls, path: Path) -> "PoiSidecar | None":
        """读 JSON；缺失/损坏 → None。"""
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or "features" not in data:
            return None
        return cls(data)

    def aligned_with(self, bbox: tuple[float, float, float, float], margin_deg: float = 0.02) -> bool:
        """本侧车 bbox 是否覆盖给定区域（含一点余量）。"""
        if self.bbox is None:
            return True  # 无 bbox 声明（如全省）→ 视为覆盖
        s, w, n, e = bbox
        bs, bw, bn, be = self.bbox
        return bs - margin_deg <= s and bw - margin_deg <= w and bn + margin_deg >= n and be + margin_deg >= e

    def _cells(self, s: float, w: float, n: float, e: float) -> Iterable[str]:
        x0, x1 = math.floor(w / self.cell_deg), math.floor(e / self.cell_deg)
        y0, y1 = math.floor(s / self.cell_deg), math.floor(n / self.cell_deg)
        for cx in range(x0, x1 + 1):
            for cy in range(y0, y1 + 1):
                yield f"{cx * self.cell_deg:.4f},{cy * self.cell_deg:.4f}"

    def features_in(self, s: float, w: float, n: float, e: float) -> list[dict]:
        """查询框覆盖的所有要素（跨格去重）。"""
        idx: set[int] = set()
        for key in self._cells(s, w, n, e):
            for i in self.grid.get(key, ()):
                idx.add(i)
        return [self.features[i] for i in idx]

    def by_group(self, s: float, w: float, n: float, e: float, group: str) -> list[dict]:
        return [f for f in self.features_in(s, w, n, e) if f["g"] == group]


def main(argv: list[str] | None = None) -> None:
    import argparse

    ap = argparse.ArgumentParser(description="从本地 PBF 构建 POI 侧车（风景/补给/负面）")
    ap.add_argument("--pbf", required=True, help="OSM PBF 路径")
    ap.add_argument("--out", required=True, help="输出 poi.json 路径")
    ap.add_argument("--bbox", default=None, help="可选 south,west,north,east（项目统一口径）")
    ap.add_argument("--cell-deg", type=float, default=DEFAULT_CELL_DEG, help="网格边长（度）")
    args = ap.parse_args(argv)

    bbox = tuple(float(x) for x in args.bbox.split(",")) if args.bbox else None
    if bbox is not None and len(bbox) != 4:
        raise SystemExit("--bbox 需 4 个数：south,west,north,east")
    out = build_sidecar(Path(args.pbf), Path(args.out), bbox=bbox, cell_deg=args.cell_deg)
    data = json.loads(out.read_text(encoding="utf-8"))
    by_group: dict[str, int] = {}
    for f in data["features"]:
        by_group[f["g"]] = by_group.get(f["g"], 0) + 1
    print(f"POI 侧车写出: {out}  要素 {len(data['features'])}  分组 {by_group}  {out.stat().st_size / 1e6:.2f} MB")


if __name__ == "__main__":
    main()