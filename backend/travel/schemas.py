"""HTTP 请求体校验。"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from .config import DEFAULT_TIMEZONE


class TripIn(BaseModel):
    name: str
    note: str = ""
    start_local: str | None = None
    end_local: str | None = None
    tz: str = DEFAULT_TIMEZONE
    tags: list[str] = []


class TripPatch(BaseModel):
    name: str | None = None
    note: str | None = None
    start_local: str | None = None
    end_local: str | None = None
    tags: list[str] | None = None


class CityIn(BaseModel):
    name: str
    lat: float | None = None
    lng: float | None = None
    note: str = ""


class PlaceIn(BaseModel):
    name: str
    kind: Literal["scene", "shop", "landmark"] = "scene"
    city_id: int | None = None
    lat: float | None = None
    lng: float | None = None
    note: str = ""


class PlacePatch(BaseModel):
    name: str | None = None
    kind: Literal["scene", "shop", "landmark"] | None = None
    city_id: int | None = None
    lat: float | None = None
    lng: float | None = None
    note: str | None = None


class VisitIn(BaseModel):
    trip_id: int | None = None
    at_local: str | None = None
    tz: str = DEFAULT_TIMEZONE
    rating: int | None = Field(default=None, ge=1, le=5)
    review: str = ""
    tags: list[str] = []
    # M2（import-draft §7）：主活动标签 / 同行人 / 坐标来源 / 轨迹增强
    label: str | None = None
    companions: list[str] = []
    pos_kind: Literal["none", "point", "entry"] = "none"
    gpx_path: str | None = None
    drawn_geojson: str | None = None
    difficulty: str | None = None


class VisitPatch(BaseModel):
    trip_id: int | None = None
    at_local: str | None = None
    tz: str | None = None
    rating: int | None = Field(default=None, ge=1, le=5)
    review: str | None = None
    tags: list[str] | None = None
    label: str | None = None
    companions: list[str] | None = None
    pos_kind: Literal["none", "point", "entry"] | None = None
    gpx_path: str | None = None
    drawn_geojson: str | None = None
    difficulty: str | None = None


class LegIn(BaseModel):
    from_text: str = ""
    to_text: str = ""
    mode: str = "其他"
    depart_local: str | None = None
    arrive_local: str | None = None
    tz: str = DEFAULT_TIMEZONE
    note: str = ""
    sort_order: int = 0
    price: float | None = None


class LegPatch(BaseModel):
    from_text: str | None = None
    to_text: str | None = None
    mode: str | None = None
    depart_local: str | None = None
    arrive_local: str | None = None
    tz: str | None = None
    note: str | None = None
    sort_order: int | None = None
    price: float | None = None


class MediaBatchIn(BaseModel):
    ids: list[int]
    action: Literal["unassign", "delete"]


# ---------- M4 路书（ADR-0008） ----------


class RoutePointIn(BaseModel):
    name: str = ""
    lat: float | None = None
    lng: float | None = None
    pos_kind: Literal["none", "city", "exact"] = "none"
    stop_type: Literal["charging", "fuel", "scene", "lodging"] | None = None
    stop_name: str = ""
    stop_note: str = ""


class RouteStopIn(BaseModel):
    name: str = ""
    lat: float | None = None
    lng: float | None = None
    pos_kind: Literal["none", "city", "exact"] = "none"
    stop_type: Literal["charging", "fuel", "scene", "lodging"] = "scene"
    stop_note: str = ""


class RouteBookIn(BaseModel):
    name: str
    mode: Literal["driving", "cycling", "walking"] = "driving"
    points: list[RoutePointIn] = []
    stops: list[RouteStopIn] = []
    loop: bool = False
    loop_center: str | None = None  # JSON {name,lat,lng}


class RouteBookPatch(BaseModel):
    name: str | None = None
    mode: Literal["driving", "cycling", "walking"] | None = None
    mileage_km: float | None = None
    mileage_manual: bool | None = None
    duration_min: float | None = None  # 预估骑行/行驶时间（分钟）
    geometry_source: Literal["engine", "override"] | None = None
    geometry_json: str | None = None
    manual_segments: str | None = None  # JSON { "<minPointId>:<maxPointId>": {a,b,line} }
    loop: bool | None = None  # 环线模式（显式）
    loop_center: str | None = None  # JSON {name,lat,lng}；空串 "" = 清除（PATCH 过滤 None，无法送 null）
    points: list[RoutePointIn] | None = None


class RoutePlanIn(BaseModel):
    """无状态规划（草稿/已存在共用）：点/停靠/手绘段全部随请求传入，不落库。

    manual_segments 为 raw JSON 字符串，key 用点序 pair（"<seqA>:<seqB>"，seq=全点数组下标）。
    """

    mode: Literal["driving", "cycling", "walking"] = "driving"
    points: list[RoutePointIn] = []
    stops: list[RouteStopIn] = []
    manual_segments: str | None = None


class RouteProfileIn(BaseModel):
    """无状态海拔/坡度剖面：仅需一条线坐标（[lng,lat]），不落库。"""

    line: dict[str, Any] | None = None


class RouteWarmIn(BaseModel):
    """异步预热走廊图：把本次规划要用的点传进来，后台建好路网图（不落盘）。

    普通路线给 points；环线给 anchor(+waypoints/center)。
    """

    mode: Literal["driving", "cycling", "walking"] = "driving"
    points: list[RoutePointIn] = []
    anchor: RoutePointIn | None = None
    waypoints: list[RoutePointIn] = []
    center: RoutePointIn | None = None
    max_perimeter_km: float = 160.0


class RouteLoopIn(BaseModel):
    """无状态环线规划（环线模式）：锚点 + 可选环绕中心/途经点，不落库。

    环绕中心（center 带坐标）→ 包围该点的最小路网环（绕景区/环湖），起点取环上离锚点最近处；
    无途经点 → 多源 BFS 收割 小/中/大 环候选；有途经点 → 闭合链（锚点→途经…→锚点）。
    manual_segments 为 raw JSON，key 用点序 pair。
    """

    mode: Literal["driving", "cycling", "walking"] = "driving"
    anchor: RoutePointIn
    waypoints: list[RoutePointIn] = []
    stops: list[RouteStopIn] = []
    center: RoutePointIn | None = None
    manual_segments: str | None = None


class RegionCityIn(BaseModel):
    """区域取数投入：一个带坐标的城市（{id?, name, lat, lng}）。"""

    id: int | None = None
    name: str = ""
    lat: float
    lng: float


class RegionEnsureIn(BaseModel):
    """触发"确保规划区域产物就绪"（切城市取数管线）。"""

    city: RegionCityIn


class TilePlanIn(BaseModel):
    """底图只读规划：给一个视口/路线 bbox（(s,w,n,e)），看是否已覆盖、缺不缺 PBF。"""

    bbox: list[float] | None = None


class TileEnsureIn(BaseModel):
    """底图按需补切：只用**本地** PBF 静默切（无本地 PBF → 返回 ``no_pbf`` 引导去设置）。

    ``allow_download`` 已弃用（下载只能在 ``/api/pbf/download`` 手动触发），保留字段仅为兼容。
    """

    bbox: list[float]
    allow_download: bool = False


class PbfResolveIn(BaseModel):
    """PBF 解析：给地名（如"成都"）或 bbox（s,w,n,e），查目标 extract 与本地是否已有。"""

    query: str | None = None
    bbox: list[float] | None = None


class PbfDownloadIn(BaseModel):
    """PBF 下载（**新区域**）：地名或 bbox；``slice``=下载后补切底图。本地已覆盖 → 400（改用更新）。"""

    query: str | None = None
    bbox: list[float] | None = None
    slice: bool = True


class PbfUpdateIn(BaseModel):
    """PBF 更新（**已下载的文件**）：按 ``rel_path`` 定位并覆盖重下；``slice``=顺带重切底图。"""

    rel_path: str
    slice: bool = False


class PbfDeleteIn(BaseModel):
    """删除本地 PBF：``rel_path`` 为数据根内相对路径（如 ``pbf/asia/china/sichuan-261006.osm.pbf``）。"""

    rel_path: str


class ParseIn(BaseModel):
    text: str
    tz: str = DEFAULT_TIMEZONE


class DemPrefetchIn(BaseModel):
    """DEM 按 bbox 后台预取（路线打开/规划后预热 3D 地形；共用同一 LRU 缓存）。"""

    bbox: list[float]  # [south, west, north, east]
    minzoom: int = 8
    maxzoom: int = 11
