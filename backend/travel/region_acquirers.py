"""区域取数（Strategy 模式，两类源解耦）：业务层只依赖 `RegionSource` 抽象。

取数策略（DESIGN §7.1）：PBF 源优先（一次下载整块 → packbuild --bbox 建路网，
全离线最完整）；不可达时降级 Overpass + 在线瓦片（路网用 Overpass 现拉现建 pack
落盘缓存；瓦片为显示层在线兜底，本源不产瓦片）。

两种源互不感知、各自实现 `ensure_region`；`acquire_region` 按注册表顺序尝试、
首个成功即返回，全部失败抛 `RegionUnavailable`。产物统一落盘 `regions/<city_id>/`。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from . import tilebuild as tb
from . import tileserver as ts
from .routing import save_pack
from .tilebuild import cells_of_bbox, grid_cell  # 供调用方/测试沿用「取数侧」入口

# 进度回调：(消息, 0..1)
Progress = Callable[[str, float], None]

# 底图切片 profile（当前仅 cycling）
_TILE_PROFILE = "cycling"


class RegionUnavailable(Exception):
    """当前源无法获取该区域（网络/超时/数据缺失）——供上层降级换源。"""


@dataclass
class RegionSpec:
    """一次取数的目标描述。

    - geofabrik_url：Geofabrik 索引解析出的最合适 extract 的 PBF URL（任意国家）；
      空 = 该源跳过、退化 Overpass。
    - bbox：Overpass 拉取范围 (south, west, north, east)；None 时由城市中心推导。
    """

    city_id: str
    city_name: str
    lat: float
    lng: float
    province: str = ""
    geofabrik_url: str | None = None
    bbox: tuple[float, float, float, float] | None = None


@dataclass
class RegionProducts:
    """取数产出的产物路径（None = 该源不产这件产物，如 Overpass 不给瓦片）。

    ``tiles_error``：底图切片**非致命**失败的原因（缺 tilemaker / 无 PBF 等）——路网包照常
    可用，仅底图留白并提示；不阻塞规划。
    """

    source: str
    pack_path: Path | None = None
    tiles_path: Path | None = None
    place_index_path: Path | None = None
    tiles_error: str | None = None


def city_bbox(lat: float, lng: float, half_deg: float = 0.25) -> tuple[float, float, float, float]:
    """城市中心 → 一个粗 bbox（Half_deg 约 ±28km，避免 Overpass 整市 504）。"""
    return (lat - half_deg, lng - half_deg, lat + half_deg, lng + half_deg)


class RegionSource(ABC):
    """区域取数统一接口。各实现互不感知，调用方只依赖此抽象。"""

    name: str = ""

    @abstractmethod
    def ensure_region(
        self,
        spec: RegionSpec,
        data_root: Path,
        progress: Progress | None = None,
    ) -> RegionProducts:
        """确保该区域产物就绪（下载/构建/缓存）；失败抛 RegionUnavailable。"""


def _http_download(dest: Path, url: str, progress: Progress | None = None) -> None:
    """通用小步下载（htpx 流式，带进度）；失败抛异常由调用方兜成 RegionUnavailable。"""
    import httpx

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124 Safari/537.36"
        )
    }
    dest.parent.mkdir(parents=True, exist_ok=True)
    with httpx.stream("GET", url, headers=headers, timeout=120) as r:
        r.raise_for_status()
        total = int(r.headers.get("content-length") or 0)
        got = 0
        with open(dest, "wb") as f:
            for chunk in r.iter_bytes(65536):
                f.write(chunk)
                got += len(chunk)
                if progress:
                    progress(f"下载 {url.rsplit('/', 1)[-1]}…", got / total if total else 0)


def _ensure_vector_tiles(
    spec: RegionSpec,
    data_root: Path,
    pbf_path: Path,
    progress: Progress | None = None,
) -> tuple[Path | None, str | None]:
    """确保该区域的**矢量底图**就绪（本地 PBF 在则切；异常吞掉，返回 (path, err)）。

    - 低档缺则顺带切省全域 z0–10 → ``regions/<province>_low.pmtiles``（登记 manifest）；
    - 高档按 bbox 吸附的 0.5° 网格格切 z11–16 → ``tmp/tiles_hi/<cell>.pmtiles``（不登记）。

    **任何异常都不抛**：返回 ``(None, err)`` 让调用方把 ``tiles_error`` 上报——路网包照常可用。
    """
    try:
        bbox = spec.bbox or city_bbox(spec.lat, spec.lng)
        province = tb._province_from_pbf(pbf_path)
        low = data_root / "regions" / f"{province}_low.pmtiles"
        if not low.exists():
            if progress:
                progress("底图：切省低档（z0–10）…", 0.5)
            tb.slice_pbf(pbf_path, low, profile=_TILE_PROFILE, bbox=None, maxzoom=tb.LOW_MAXZOOM)
            tb._make_low_manifest_entry(data_root, low, pbf_path, _TILE_PROFILE, tb.LOW_MAXZOOM)
        cells = cells_of_bbox(bbox)
        temp_dir = data_root / "tmp" / "tiles_hi"
        for cell in cells:
            target = temp_dir / f"{cell}.pmtiles"
            if target.exists():
                ts.record_temp_use(cell)
                continue
            if progress:
                progress(f"底图：切 {cell}（z11–16）…", 0.7)
            s, w, n, e = tb.cell_bounds(cell)
            tb.slice_pbf(
                pbf_path, target, profile=_TILE_PROFILE, bbox=(w, s, e, n), maxzoom=tb.HIGH_MAXZOOM
            )
            ts.record_temp_use(cell)
        ts.enforce_temp_cap(data_root, keep_cells=set(cells))
        return temp_dir, None
    except Exception as exc:  # 缺 tilemaker / 切片失败等——非致命
        if progress:
            progress("底图切片不可用（缺 tilemaker？）", 0.8)
        return None, f"底图切片不可用: {exc}"


class GeofabrikPbfSource(RegionSource):
    """PBF 源：Geofabrik 省级 extract → packbuild(--bbox) 建路网（全离线，优先）。

    瓦片/地名索引先置 None（MVP 只保证路网；tilebuild/build_index 后接可在此扩展）。
    """

    name = "geofabrik"

    def ensure_region(
        self,
        spec: RegionSpec,
        data_root: Path,
        progress: Progress | None = None,
    ) -> RegionProducts:
        if not spec.geofabrik_url:
            raise RegionUnavailable("缺少 Geofabrik extract URL（索引解析失败）")
        # 本地 PBF 沿 extract URL 的路径层级落盘（任意国家：pbf/asia/china/sichuan-latest.osm.pbf）
        url_path = spec.geofabrik_url.split("//", 1)[-1]
        pbf = data_root / "pbf" / url_path.lstrip("/")
        pack = data_root / "regions" / spec.city_id / "pack.json"
        if pack.exists():
            if progress:
                progress("Geofabrik 产物缓存命中", 1.0)
        else:
            try:
                if not pbf.exists():
                    if progress:
                        progress("Geofabrik：下载区域 PBF…", 0.1)
                    _http_download(pbf, spec.geofabrik_url, progress)
                if progress:
                    progress("Geofabrik：构建路网包…", 0.8)
                # 与 build-routing-pack.sh 同口径：pyrosm 读 PBF → RoutingGraph（--bbox 局限本域）
                from .packbuild import pbf_to_graph

                # spec.bbox 是 Overpass 顺序 (s,w,n,e)；pyrosm 要 (w,s,e,n=minlon,minlat,maxlon,maxlat)
                py_bbox = (
                    (spec.bbox[1], spec.bbox[0], spec.bbox[3], spec.bbox[2]) if spec.bbox else None
                )
                graph = pbf_to_graph(pbf, bbox=py_bbox)
                pack.parent.mkdir(parents=True, exist_ok=True)
                save_pack(graph, pack)
                if progress:
                    progress("Geofabrik：建包完成", 1.0)
            except Exception as exc:
                raise RegionUnavailable(f"Geofabrik 获取失败: {exc}") from exc

        # pack 命中与否都尝试补切底图（本地 PBF 在则切；失败只记 tiles_error，不阻塞）
        if pbf.exists():
            tiles_path, tiles_error = _ensure_vector_tiles(spec, data_root, pbf, progress)
        else:
            tiles_path, tiles_error = None, "本地无该区域 PBF，跳过底图切片"
        return RegionProducts(
            source=self.name, pack_path=pack, tiles_path=tiles_path, tiles_error=tiles_error
        )


class OverpassSource(RegionSource):
    """Overpass 源：按城市 bbox 现拉路网 → 建 pack 落盘缓存（不产瓦片，显示层在线瓦片兜底）。"""

    name = "overpass"

    def ensure_region(
        self,
        spec: RegionSpec,
        data_root: Path,
        progress: Progress | None = None,
    ) -> RegionProducts:
        pack = data_root / "regions" / spec.city_id / "pack.json"
        if pack.exists():
            if progress:
                progress("Overpass 产物缓存命中", 1.0)
            return RegionProducts(source=self.name, pack_path=pack)
        bbox = spec.bbox or city_bbox(spec.lat, spec.lng)
        if progress:
            progress("Overpass：现拉路网…", 0.2)
        try:
            from .overpass_build import fetch_overpass_roads, overpass_json_to_graph

            data = fetch_overpass_roads(bbox)
            graph = overpass_json_to_graph(data)
            pack.parent.mkdir(parents=True, exist_ok=True)
            save_pack(graph, pack)
            if progress:
                progress("Overpass：建包完成", 1.0)
        except Exception as exc:
            raise RegionUnavailable(f"Overpass 获取失败: {exc}") from exc
        return RegionProducts(source=self.name, pack_path=pack)


def spec_from_city(city: dict[str, Any], province: str = "") -> RegionSpec:
    """从城市字典（{id,name,lat,lng}）构造取数目标（不经索引在线解析，供显式指定用）。"""
    return RegionSpec(
        city_id=str(city.get("id", city.get("name", ""))),
        city_name=city.get("name", ""),
        lat=float(city.get("lat") or 0.0),
        lng=float(city.get("lng") or 0.0),
        province=province,
    )


DEFAULT_SOURCES: list[RegionSource] = [GeofabrikPbfSource(), OverpassSource()]


class GeofabrikIndex:
    """Geofabrik 区域索引（官方 index-v1.json，机器可读、自动更新）。

    按**城市坐标**对索引条目做 bbox 点包含解析：挑出覆盖该点且 PBF 体积极最小的
    extract（即"最深/最对应的那块"）。**任意国家/任意粒度通用**，无需内建省市表；
    索引不可达 / 无匹配 → 返回 None（PBF 源自动跳过、退化 Overpass）。
    """

    _URL = "https://download.geofabrik.de/index-v1.json"
    _UA = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124 Safari/537.36"
        )
    }
    _TTL_S = 300.0  # 内存缓存 5 分钟

    def __init__(self) -> None:
        self._features: list[dict[str, Any]] = []
        self._at = 0.0

    def _ensure(self) -> None:
        import time

        import httpx

        now = time.time()
        if self._features and now - self._at < self._TTL_S:
            return
        r = httpx.get(self._URL, headers=self._UA, timeout=30)
        r.raise_for_status()
        self._features = r.json().get("features", [])
        self._at = time.time()

    @staticmethod
    def _feature_bbox(f: dict[str, Any]) -> tuple[float, float, float, float] | None:
        """条目覆盖框 (s,w,n,e)：properties.bbox 或 GeoJSON 几何包络。"""
        props = f.get("properties") or {}
        bb = props.get("bbox")
        if bb and len(bb) >= 4:
            return (float(bb[1]), float(bb[0]), float(bb[3]), float(bb[2]))
        geom = f.get("geometry")
        coords = (geom or {}).get("coordinates")
        if not coords:
            return None
        ring = coords[0] if isinstance(coords[0], list) else coords
        pts = [(float(p[0]), float(p[1])) for p in ring if isinstance(p, list) and len(p) >= 2]
        if not pts:
            return None
        lons = [x for x, _ in pts]
        lats = [y for _, y in pts]
        return (min(lats), min(lons), max(lats), max(lons))

    def resolve_extract_url(self, lat: float, lng: float) -> str | None:
        """覆盖该点、PBF 体积最小（最深）的 extract 下载 URL；失败/无匹配 → None。"""
        props = self._best_extract(lat, lng)
        return ((props or {}).get("urls") or {}).get("pbf")

    def resolve_extract(self, lat: float, lng: float) -> dict[str, Any] | None:
        """覆盖该点的最合适 extract 的 ``properties``（含 urls/size），无匹配 → None。"""
        return self._best_extract(lat, lng)

    def _best_extract(self, lat: float, lng: float) -> dict[str, Any] | None:
        try:
            self._ensure()
        except Exception:
            return None
        best: dict[str, Any] | None = None
        best_area = float("inf")
        for f in self._features:
            props = f.get("properties") or {}
            urls = props.get("urls") or {}
            if not urls.get("pbf"):
                continue
            bb = self._feature_bbox(f)
            if not bb:
                continue
            s, w, n, e = bb
            if s <= lat <= n and w <= lng <= e:
                area = (n - s) * (e - w)
                if best is None or area < best_area:
                    best, best_area = props, area
        return best


_GEOFABRIK_INDEX = GeofabrikIndex()


def resolve_extract_url(lat: float, lng: float) -> str | None:
    """模块级便捷入口：覆盖该点的最合适 extract PBF URL（失败 → None）。"""
    return _GEOFABRIK_INDEX.resolve_extract_url(lat, lng)


def resolve_extract(lat: float, lng: float) -> dict[str, Any] | None:
    """模块级便捷入口：覆盖该点的 extract ``properties``（含 urls/size），无匹配 → None。"""
    return _GEOFABRIK_INDEX.resolve_extract(lat, lng)


def build_spec(city: dict[str, Any]) -> RegionSpec:
    """城市字典（{id?,name,lat,lng}）→ 取数目标：坐标 → Geofabrik 索引空间解析出 PBF URL。"""
    lat = float(city.get("lat") or 0.0)
    lng = float(city.get("lng") or 0.0)
    return RegionSpec(
        city_id=str(city.get("id", city.get("name", ""))),
        city_name=city.get("name", ""),
        lat=lat,
        lng=lng,
        geofabrik_url=_GEOFABRIK_INDEX.resolve_extract_url(lat, lng) if lat and lng else None,
    )


def acquire_region(
    spec: RegionSpec,
    data_root: Path,
    progress: Progress | None = None,
    sources: list[RegionSource] | None = None,
) -> RegionProducts:
    """按序尝试各源（PBF 优先），首个成功即返回；全部失败抛 RegionUnavailable。"""
    data_root = Path(data_root)
    errors: list[str] = []
    for src in sources or DEFAULT_SOURCES:
        if progress:
            progress(f"尝试{src.name}…", 0.0)
        try:
            return src.ensure_region(spec, data_root, progress)
        except RegionUnavailable as exc:
            errors.append(f"{src.name}: {exc}")
            if progress:
                progress(f"{src.name} 不可用", 0.0)
    raise RegionUnavailable("；".join(errors))
