"""领域仓储：数据根目录内所有读写操作的唯一入口。"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.engine import Engine

from . import backup
from . import city_coords as city_coords_table
from . import dem
from . import media as media_lib
from .gpx import routebook_to_gpx
from .routing import (
    AStarBudgetExceeded,
    RoutingGraph,
    _ALT_PROFILES,
    _a_star,
    _edges_between,
    _nearest_node,
    _path_edges,
    graph_bbox,
    haversine_km,
    plan_enclosing_loop,
    plan_loop_candidates,
    plan_route,
    route_time_min,
)
from .poi_sidecar import PoiSidecar
from .quality import _min_dist_to_polyline_m, key_landmarks, score_route
from .config import DEFAULT_TIMEZONE, ensure_layout, resolve_data_root
from .db import connect
from .models import (
    City,
    Media,
    Place,
    RouteBook,
    RoutePoint,
    RouteStop,
    StoredFile,
    TransportLeg,
    Trip,
    Visit,
    _now_epoch,
)

_MODES = ("driving", "cycling", "walking")
_POS_KINDS = ("none", "city", "exact")
_STOP_TYPES = ("charging", "fuel", "scene", "lodging")
from .timeutil import to_epoch, to_local_iso


def _parse_list(raw: str) -> list[str]:
    """JSON 数组文本 -> list；损坏/非数组返回空（标签与同行人共用）。"""
    try:
        value = json.loads(raw)
        return value if isinstance(value, list) else []
    except (ValueError, TypeError):
        return []


def _dump_list(values: list[str] | None) -> str:
    return json.dumps(values or [], ensure_ascii=False)


def _parse_tags(raw: str) -> list[str]:
    return _parse_list(raw)


def _dump_tags(tags: list[str] | None) -> str:
    return _dump_list(tags)


def _norm_route_points(points: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    for i, p in enumerate(points or []):
        pos_kind = (p.get("pos_kind") or "none").lower()
        stop_type = p.get("stop_type")
        if pos_kind not in _POS_KINDS:
            raise ValueError(f"未知坐标来源: {pos_kind}")
        if stop_type is not None and stop_type not in _STOP_TYPES:
            raise ValueError(f"未知停靠类型: {stop_type}")
    return [
        {
            "seq": i,
            "name": (p.get("name") or ""),
            "lat": p.get("lat"),
            "lng": p.get("lng"),
            "pos_kind": (p.get("pos_kind") or "none").lower(),
            "stop_type": p.get("stop_type"),
            "stop_name": (p.get("stop_name") or ""),
            "stop_note": (p.get("stop_note") or ""),
        }
        for i, p in enumerate(points or [])
    ]


def _norm_route_stops(stops: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    for i, st in enumerate(stops or []):
        pos_kind = (st.get("pos_kind") or "none").lower()
        stop_type = (st.get("stop_type") or "scene").lower()
        if pos_kind not in _POS_KINDS:
            raise ValueError(f"未知坐标来源: {pos_kind}")
        if stop_type not in _STOP_TYPES:
            raise ValueError(f"未知停靠类型: {stop_type}")
    return [
        {
            "seq": i,
            "name": (st.get("name") or ""),
            "lat": st.get("lat"),
            "lng": st.get("lng"),
            "pos_kind": (st.get("pos_kind") or "none").lower(),
            "stop_type": (st.get("stop_type") or "scene").lower(),
            "stop_note": (st.get("stop_note") or ""),
        }
        for i, st in enumerate(stops or [])
    ]


def _fetch_route_points(s: Session, routebook_id: int) -> list[dict[str, Any]]:
    rows = s.scalars(
        select(RoutePoint).where(RoutePoint.routebook_id == routebook_id).order_by(RoutePoint.seq)
    ).all()
    return [_point_dict(p) for p in rows]


def _fetch_route_stops(s: Session, routebook_id: int) -> list[dict[str, Any]]:
    rows = s.scalars(
        select(RouteStop).where(RouteStop.routebook_id == routebook_id).order_by(RouteStop.seq)
    ).all()
    return [_stop_dict(st) for st in rows]


def _replace_route_points(s: Session, routebook_id: int, points: list[dict[str, Any]]) -> None:
    s.execute(delete(RoutePoint).where(RoutePoint.routebook_id == routebook_id))
    for p in points:
        s.add(RoutePoint(routebook_id=routebook_id, **p))


def _replace_route_stops(s: Session, routebook_id: int, stops: list[dict[str, Any]]) -> None:
    s.execute(delete(RouteStop).where(RouteStop.routebook_id == routebook_id))
    for st in stops:
        s.add(RouteStop(routebook_id=routebook_id, **st))


def _pts_bbox(pts: list[tuple[float, float]]) -> tuple[float, float, float, float]:
    """(lat,lng) 序列 → ``(south, west, north, east)``。"""
    lats = [p[0] for p in pts]
    lngs = [p[1] for p in pts]
    return (min(lats), min(lngs), max(lats), max(lngs))


def _covers_bbox(outer: tuple[float, float, float, float], inner: tuple[float, float, float, float]) -> bool:
    """outer(s,w,n,e) 是否覆盖 inner。"""
    return outer[0] <= inner[0] and outer[1] <= inner[1] and outer[2] >= inner[2] and outer[3] >= inner[3]


# 走廊命中判定留的余量（km）：请求点擦着带边也认，省一次 5–8s 重建
_CORRIDOR_MARGIN_KM = 2.0

# 走廊建图互斥：让"进锁前判缓存"与"真正开建"之间没有窗口——否则预热任务刚建好的图会被
# 排队中的规划请求无视、白白再建一遍（实测并发 20.7s vs 复用 3.2s）。见 `_ensure_corridor_graph`。
_CORRIDOR_BUILD_LOCK = threading.Lock()


def _corridor_covers(shape: dict | None, points: list[tuple[float, float]]) -> bool:
    """``points``（(lat,lng)）是否**都落在该走廊内**（``shape`` 见 ``corridor.line_corridor``）。

    **不能只看 bbox**。走廊现在是**带状**的（`osmium extract -p` 多边形裁剪），而图的节点
    bbox 仍然等于那个外接矩形——矩形四角压根没有路。拿 bbox 判"覆盖"会在角上误命中，
    取回一张不连通的图，引擎算不出路 → 静默退化成两点直线（`time_min=0`，从响应上很难
    看出错）。实测：先规划成都→都江堰（斜向大走廊），紧接着规划天府广场→龙泉驿——两点
    都在前者的 bbox 内、却都在带外，于是拿到一条 21.8km 的"直线路线"。
    """
    if shape is None or not points:
        return False
    if "anchor" in shape:  # 圆盘（环线）
        a = shape["anchor"]
        r = float(shape["radius_km"]) + _CORRIDOR_MARGIN_KM
        return all(haversine_km(a[0], a[1], la, ln) <= r for la, ln in points)
    pts = shape.get("points") or []
    if not pts:
        return False
    lim_m = (float(shape["buffer_km"]) + _CORRIDOR_MARGIN_KM) * 1000.0
    if len(pts) == 1:  # 单点走廊（/nearest-road）：退化成点到点距离
        return all(haversine_km(pts[0][0], pts[0][1], la, ln) * 1000.0 <= lim_m for la, ln in points)
    line = [[ln, la] for la, ln in pts]  # [[lat,lng]] → _min_dist_to_polyline_m 要的 [[lng,lat]]
    return all(_min_dist_to_polyline_m(la, ln, line) <= lim_m for la, ln in points)


def _request_points(points: list, loop: dict | None) -> list[tuple[float, float]]:
    """本次请求里"必须落在走廊内"的点（(lat,lng)）：路线=各途经点；环线=锚点(+环绕中心)。"""
    if loop is not None:
        out = [(float(loop["anchor"][0]), float(loop["anchor"][1]))]
        c = loop.get("center")
        if c:
            out.append((float(c[0]), float(c[1])))
        return out
    return [
        (float(p["lat"]), float(p["lng"]))
        for p in points
        if p.get("lat") is not None and p.get("lng") is not None
    ]


def _needed_bbox(points: list, loop: dict | None) -> tuple[float, float, float, float] | None:
    """本次规划要覆盖的走廊框（s,w,n,e）；点数不足/无锚点 → None。"""
    from .corridor import buffer_km_for, corridor_bbox, loop_bbox

    if loop is not None:
        return loop_bbox(loop["anchor"], loop["radius_km"])
    pts = [
        (float(p["lat"]), float(p["lng"]))
        for p in points
        if p.get("lat") is not None and p.get("lng") is not None
    ]
    if not pts:
        return None
    if len(pts) == 1:
        return corridor_bbox(pts, buffer_km_for(pts))
    return _pts_bbox(pts)


def _loop_radius_km(
    anchor: tuple[float, float],
    pts: list[tuple[float, float]],
    max_perimeter_km: float,
) -> float:
    """环线走廊半径：周长上限反推的基础值 + 到最远输入点（途经点/环绕中心）的距离。

    单锚点时取基础值（≈周长上限/(2π)）；有途经点/中心点时要够把它们包进来。
    """
    from .corridor import _MIN_BUFFER_KM

    base = max(_MIN_BUFFER_KM, max_perimeter_km / 6.283185307179586)
    far = max((haversine_km(anchor[0], anchor[1], p[0], p[1]) for p in pts), default=0.0)
    return base + far


class Archive:
    """一个数据根目录 = 一个 Archive 实例；所有路径相对，绝对路径只在本类内从数据根推导。"""

    def __init__(
        self,
        data_root: str | Path | None = None,
        routing_graph: RoutingGraph | None = None,
        region_id: str = "chengdu",
    ) -> None:
        self.root = resolve_data_root(data_root)
        ensure_layout(self.root)
        self._engine, self._factory = connect(self.root)
        # M4 路书：轻量路由图（真实图来自区域路网包构建工具，ADR-0008）
        self._routing_graph = routing_graph
        # 骑行质量评分用的 POI 侧车；与图**成对**存在（同一次走廊建图的副产物，见
        # packbuild.build_graph_subprocess）。图在它就在，图清它就清——不单独落盘、不单独载入。
        self._poi_sidecar: PoiSidecar | None = None
        # 产出当前图的**走廊几何**（corridor.line_corridor / loop_corridor 描述）。
        # 判"能不能复用"要靠它而不是图的 bbox——带状的走廊和它的外接矩形不是一回事，
        # 见 _corridor_covers。
        self._corridor_shape: dict | None = None
        # 当前规划区域（产物目录 regions/<region_id>/；多区域并存时切换此 id）。
        self.region_id = region_id

    def close(self) -> None:
        self._engine.dispose()

    def release_routing_graph(self) -> None:
        """释放进程内路网图**及其 POI 侧车**（离开编辑器 / 切城市时调用，回收内存）。

        两个必须一起清：侧车是为这张图那条走廊抽的，留下它既没有配套的图可用，又会
        在常驻进程里一直占着（这正是当初内存化重构要避免的）。
        """
        self._routing_graph = None
        self._poi_sidecar = None
        self._corridor_shape = None

    def warm_graph(self, points: list, mode: str = "driving", *, loop: dict | None = None) -> bool:
        """按需建好本次规划要用的走廊图并缓存（供异步预热；不落盘）。

        返回**该走廊是否真被覆盖**——建不出时 `_graph_for_points` 会回退当前图，
        那种情况不算就绪（否则预热会误报成功）。
        """
        self._graph_for_points(points or [], mode, loop=loop)
        return self.graph_ready_for(points, loop=loop)

    def graph_ready_for(self, points: list, *, loop: dict | None = None) -> bool:
        """当前进程内图是否已覆盖本次规划所需走廊（**不建图**，供预热端点快判）。"""
        return self._corridor_hit(_request_points(points, loop), need=_needed_bbox(points, loop))

    def _corridor_hit(
        self,
        pts: list[tuple[float, float]],
        *,
        need: tuple[float, float, float, float] | None = None,
    ) -> bool:
        """当前图能罩住这次请求吗？bbox 只当**快筛**，真正的判据是"点是否落在带内"。

        只用 bbox 会在带子外接矩形的角上误命中（那里没有路），见 :func:`_corridor_covers`。
        """
        if self._routing_graph is None:
            return False
        if need is not None and not _covers_bbox(graph_bbox(self._routing_graph), need):
            return False
        if self._corridor_shape is None:
            # 图是**注入**的（`Archive(routing_graph=...)` / `create_app` 的同名参数），没有
            # 产出它的走廊几何，只能退回 bbox 判定——与加带裁之前的历史行为一致。自建的图
            # 一定会记下几何，所以那条路径永远是精确判定。
            return True
        return _corridor_covers(self._corridor_shape, pts)

    def _session(self) -> Session:
        return self._factory()

    def _reconnect(self) -> None:
        self._engine.dispose()
        ensure_layout(self.root)
        self._engine, self._factory = connect(self.root)

    def _poi(self) -> PoiSidecar | None:
        """当前走廊的 POI 侧车——就是随 `self._routing_graph` 一起建出来的那份。

        未建图 / 侧车抽取失败 → None（`score_scenery` 会把风景维度剔除，不报错）。
        """
        return self._poi_sidecar

    def abs_path(self, rel: str) -> Path:
        return self.root / rel

    # ---------- Trips ----------

    def create_trip(
        self,
        name: str,
        note: str = "",
        start_local: str | None = None,
        end_local: str | None = None,
        tz: str = DEFAULT_TIMEZONE,
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        trip = Trip(
            name=name,
            note=note,
            start_local=to_local_iso(start_local, tz),
            start_tz=tz,
            start_epoch=to_epoch(start_local, tz),
            end_local=to_local_iso(end_local, tz),
            end_tz=tz,
            end_epoch=to_epoch(end_local, tz),
            tags=_dump_tags(tags),
        )
        with self._session() as s:
            s.add(trip)
            s.commit()
            return _trip_dict(trip)

    def list_trips(self) -> list[dict[str, Any]]:
        with self._session() as s:
            rows = s.scalars(select(Trip).order_by(Trip.start_epoch.desc(), Trip.id.desc())).all()
            return [_trip_dict(t) for t in rows]

    def get_trip(self, trip_id: int) -> dict[str, Any] | None:
        with self._session() as s:
            trip = s.get(Trip, trip_id)
            return _trip_dict(trip) if trip else None

    def update_trip(self, trip_id: int, fields: dict[str, Any]) -> dict[str, Any]:
        allowed = {"name", "note", "start_local", "end_local", "tags"}
        with self._session() as s:
            trip = s.get(Trip, trip_id)
            if trip is None:
                raise ValueError(f"行程不存在: {trip_id}")
            for key, value in fields.items():
                if key not in allowed:
                    continue
                if key == "tags":
                    setattr(trip, "tags", _dump_tags(value))
                elif key in ("start_local", "end_local"):
                    col = "start" if key == "start_local" else "end"
                    tz = getattr(trip, f"{col}_tz")
                    setattr(trip, key, to_local_iso(value, tz))
                    setattr(trip, f"{col}_epoch", to_epoch(value, tz))
                else:
                    setattr(trip, key, value)
            s.commit()
            return _trip_dict(trip)

    def delete_trip(self, trip_id: int) -> None:
        with self._session() as s:
            trip = s.get(Trip, trip_id)
            if trip is None:
                raise ValueError(f"行程不存在: {trip_id}")
            s.execute(update(Media).where(Media.trip_id == trip_id).values(trip_id=None))
            s.delete(trip)
            s.commit()

    # ---------- Cities ----------

    def create_city(
        self, name: str, lat: float | None = None, lng: float | None = None, note: str = ""
    ) -> dict[str, Any]:
        # 城市级点亮兜底（草案 §5）：未显式给坐标时取内置中心坐标表，仅点亮用、不参与识别
        if lat is None and lng is None:
            center = city_coords_table.lookup(name)
            if center is not None:
                lat, lng = center
        with self._session() as s:
            if s.scalar(select(City).where(City.name == name)) is not None:
                raise ValueError(f"城市已存在: {name}")
            city = City(name=name, lat=lat, lng=lng, note=note)
            s.add(city)
            s.commit()
            return _city_dict(city)

    def list_cities(self, lit_only: bool = False) -> list[dict[str, Any]]:
        q = (
            select(City, func.count(func.distinct(Visit.id)), func.count(func.distinct(Place.id)))
            .outerjoin(Place, Place.city_id == City.id)
            .outerjoin(Visit, Visit.place_id == Place.id)
            .group_by(City.id)
            .order_by(City.name)
        )
        if lit_only:
            q = q.having(func.count(func.distinct(Visit.id)) > 0)
        with self._session() as s:
            rows = s.execute(q).all()
            return [
                _city_dict(city, visit_count=int(visit_count or 0), place_count=int(place_count or 0))
                for city, visit_count, place_count in rows
            ]

    def get_city(self, city_id: int) -> dict[str, Any] | None:
        with self._session() as s:
            city = s.get(City, city_id)
            return _city_dict(city) if city else None

    # ---------- Places ----------

    def create_place(
        self,
        name: str,
        kind: str = "scene",
        city_id: int | None = None,
        lat: float | None = None,
        lng: float | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        if kind not in ("scene", "shop", "landmark"):
            raise ValueError(f"未知地点类型: {kind}")
        with self._session() as s:
            place = Place(name=name, kind=kind, city_id=city_id, lat=lat, lng=lng, note=note)
            s.add(place)
            s.commit()
            return _place_dict(place)

    def list_places(
        self,
        city_id: int | None = None,
        kind: str | None = None,
        lit_only: bool = False,
    ) -> list[dict[str, Any]]:
        q = (
            select(Place, func.count(func.distinct(Visit.id)))
            .outerjoin(Visit, Visit.place_id == Place.id)
            .group_by(Place.id)
            .order_by(Place.name)
        )
        if city_id is not None:
            q = q.where(Place.city_id == city_id)
        if kind is not None:
            q = q.where(Place.kind == kind)
        if lit_only:
            q = q.having(func.count(func.distinct(Visit.id)) > 0)
        with self._session() as s:
            rows = s.execute(q).all()
            return [_place_dict(place, visit_count=int(visit_count or 0)) for place, visit_count in rows]

    def update_place(self, place_id: int, fields: dict[str, Any]) -> dict[str, Any]:
        allowed = {"name", "kind", "city_id", "lat", "lng", "note"}
        with self._session() as s:
            place = s.get(Place, place_id)
            if place is None:
                raise ValueError(f"地点不存在: {place_id}")
            for key, value in fields.items():
                if key in allowed:
                    setattr(place, key, value)
            s.commit()
            return _place_dict(place)

    def delete_place(self, place_id: int) -> None:
        with self._session() as s:
            place = s.get(Place, place_id)
            if place is None:
                raise ValueError(f"地点不存在: {place_id}")
            s.delete(place)
            s.flush()
            s.execute(
                update(Media)
                .where(Media.visit_id.is_(None), Media.status == "attached")
                .values(status="pending")
            )
            s.commit()

    # ---------- Visits ----------

    def create_visit(
        self,
        place_id: int,
        trip_id: int | None = None,
        at_local: str | None = None,
        tz: str = DEFAULT_TIMEZONE,
        rating: int | None = None,
        review: str = "",
        tags: list[str] | None = None,
        label: str | None = None,
        companions: list[str] | None = None,
        pos_kind: str = "none",
        gpx_path: str | None = None,
        drawn_geojson: str | None = None,
        difficulty: str | None = None,
    ) -> dict[str, Any]:
        if rating is not None and not 1 <= rating <= 5:
            raise ValueError("评分需在 1-5 之间")
        if pos_kind not in ("none", "point", "entry"):
            raise ValueError(f"未知坐标来源: {pos_kind}")
        with self._session() as s:
            place = s.get(Place, place_id)
            if place is None:
                raise ValueError(f"地点不存在: {place_id}")
            visit = Visit(
                place_id=place_id,
                trip_id=trip_id,
                at_local=to_local_iso(at_local, tz),
                at_tz=tz,
                at_epoch=to_epoch(at_local, tz),
                rating=rating,
                review=review,
                place_name_snapshot=place.name,
                tags=_dump_tags(tags),
                label=label,
                companions=_dump_list(companions),
                pos_kind=pos_kind,
                gpx_path=gpx_path,
                drawn_geojson=drawn_geojson,
                difficulty=difficulty,
            )
            s.add(visit)
            s.commit()
            return _visit_dict(visit)

    def list_visits(self, place_id: int | None = None, trip_id: int | None = None) -> list[dict[str, Any]]:
        q = select(Visit).order_by(Visit.at_epoch.desc().nulls_last(), Visit.id.desc())
        if place_id is not None:
            q = q.where(Visit.place_id == place_id)
        if trip_id is not None:
            q = q.where(Visit.trip_id == trip_id)
        with self._session() as s:
            rows = s.scalars(q).all()
            return [_visit_dict(v) for v in rows]

    def delete_visit(self, visit_id: int) -> None:
        with self._session() as s:
            visit = s.get(Visit, visit_id)
            if visit is None:
                raise ValueError(f"到访记录不存在: {visit_id}")
            s.execute(update(Media).where(Media.visit_id == visit_id).values(status="pending"))
            s.delete(visit)
            s.commit()

    def update_visit(self, visit_id: int, fields: dict[str, Any]) -> dict[str, Any]:
        """仅更新非 None 字段（Schema Patch 语义，见 TripPatch 先例）；at_local+tz 重算 epoch。"""
        allowed = {
            "at_local", "tz", "rating", "review", "tags", "label",
            "companions", "pos_kind", "gpx_path", "drawn_geojson", "difficulty",
        }
        with self._session() as s:
            visit = s.get(Visit, visit_id)
            if visit is None:
                raise ValueError(f"到访记录不存在: {visit_id}")
            for key, value in fields.items():
                if key not in allowed or value is None:
                    continue
                if key in ("tags", "companions"):
                    setattr(visit, key, _dump_list(value))
                elif key == "at_local":
                    tz = fields.get("tz") or visit.at_tz
                    visit.at_local = to_local_iso(value, tz)
                    visit.at_tz = tz
                    visit.at_epoch = to_epoch(value, tz)
                elif key == "tz":
                    visit.at_tz = value
                    visit.at_epoch = to_epoch(visit.at_local, value)
                elif key == "rating" and not 1 <= value <= 5:
                    raise ValueError("评分需在 1-5 之间")
                elif key == "pos_kind" and value not in ("none", "point", "entry"):
                    raise ValueError(f"未知坐标来源: {value}")
                else:
                    setattr(visit, key, value)
            s.commit()
            return _visit_dict(visit)

    # ---------- Media ----------

    def ingest_media_path(
        self,
        src: Path,
        filename: str,
        visit_id: int | None = None,
        trip_id: int | None = None,
        city_id: int | None = None,
        taken_at_local: str | None = None,
        tz: str = DEFAULT_TIMEZONE,
        gps_lat: float | None = None,
        gps_lng: float | None = None,
        gps_accuracy: float | None = None,
    ) -> dict[str, Any]:
        kind = media_lib.detect_kind(filename)
        key = media_lib.compute_dedupe_key(src, kind)
        # 坐标三级兜底第一级（草案 §3）：照片自带 EXIF GPS 则自动取坐标；读不到/已显式传入则不覆盖
        if kind == "photo" and gps_lat is None and gps_lng is None:
            exif_lat, exif_lng, _acc = media_lib.read_exif_gps(src)
            if exif_lat is not None:
                gps_lat, gps_lng = exif_lat, exif_lng
        with self._session() as s:
            existing = s.scalar(select(StoredFile).where(StoredFile.dedupe_key == key))
            stored = media_lib.ingest_file(self.root, src, filename, existing)
            if existing is None:
                s.add(stored)
                s.flush()
            item = Media(
                stored_file_id=stored.id,
                visit_id=visit_id,
                trip_id=trip_id,
                city_id=city_id,
                status="attached" if visit_id is not None else "pending",
                kind=kind,
                taken_at_local=to_local_iso(taken_at_local, tz),
                taken_at_tz=tz,
                taken_at_epoch=to_epoch(taken_at_local, tz),
                gps_lat=gps_lat,
                gps_lng=gps_lng,
                gps_accuracy=gps_accuracy,
            )
            s.add(item)
            s.commit()
            return _media_dict(item, stored)

    def list_media(
        self, visit_id: int | None = None, trip_id: int | None = None, status: str | None = None
    ) -> list[dict[str, Any]]:
        q = select(Media, StoredFile).join(StoredFile, Media.stored_file_id == StoredFile.id)
        if visit_id is not None:
            q = q.where(Media.visit_id == visit_id)
        if trip_id is not None:
            q = q.where(Media.trip_id == trip_id)
        if status is not None:
            q = q.where(Media.status == status)
        q = q.order_by(Media.taken_at_epoch.desc().nulls_last(), Media.id.desc())
        with self._session() as s:
            rows = s.execute(q).all()
            return [_media_dict(item, stored) for item, stored in rows]

    def get_media(self, media_id: int) -> tuple[Media, StoredFile] | None:
        with self._session() as s:
            q = (
                select(Media, StoredFile)
                .join(StoredFile, Media.stored_file_id == StoredFile.id)
                .where(Media.id == media_id)
            )
            row = s.execute(q).first()
            return (row[0], row[1]) if row else None

    def delete_media(self, media_id: int) -> None:
        with self._session() as s:
            item = s.get(Media, media_id)
            if item is None:
                raise ValueError(f"媒体不存在: {media_id}")
            s.delete(item)
            s.commit()

    def batch_media(self, media_ids: list[int], action: str) -> dict[str, int]:
        """批量操作媒体（草案 §8.2）：unassign=解绑回 pending（不删文件）；delete=删行。单事务。"""
        if action not in ("unassign", "delete"):
            raise ValueError(f"未知批量操作: {action}")
        if not media_ids:
            raise ValueError("未指定媒体")
        with self._session() as s:
            rows = s.scalars(select(Media).where(Media.id.in_(media_ids))).all()
            if len(rows) != len(set(media_ids)):
                raise ValueError("存在不存在的媒体 id")
            if action == "unassign":
                for item in rows:
                    item.visit_id = None
                    item.status = "pending"
            else:
                for item in rows:
                    s.delete(item)
            s.commit()
        return {"updated": len(rows)}

    def ensure_thumb(self, media_id: int) -> str | None:
        pair = self.get_media(media_id)
        if pair is None:
            raise ValueError(f"媒体不存在: {media_id}")
        item, stored = pair
        thumb = media_lib.ensure_thumbnail(self.root, stored)
        return None if thumb is None else f"thumbs/{stored.id}.jpg"

    def media_abs_path(self, media_id: int) -> Path:
        pair = self.get_media(media_id)
        if pair is None:
            raise ValueError(f"媒体不存在: {media_id}")
        _item, stored = pair
        return self.abs_path(stored.rel_path)

    # ---------- Dashboard ----------

    def dashboard(self) -> dict[str, Any]:
        with self._session() as s:
            lit_city_count = int(
                s.scalar(
                    select(func.count(func.distinct(City.id)))
                    .select_from(City)
                    .join(Place, Place.city_id == City.id)
                    .join(Visit, Visit.place_id == Place.id)
                )
                or 0
            )
            label_rows = s.execute(
                select(Visit.label, func.count())
                .where(Visit.label.isnot(None))
                .group_by(Visit.label)
                .order_by(func.count().desc())
            ).all()
            stats = {
                "cities_lit": lit_city_count,
                "cities": int(s.scalar(select(func.count(City.id))) or 0),
                "places": int(s.scalar(select(func.count(Place.id))) or 0),
                "visits": int(s.scalar(select(func.count(Visit.id))) or 0),
                "media": int(s.scalar(select(func.count(Media.id))) or 0),
                "media_pending": int(
                    s.scalar(select(func.count(Media.id)).where(Media.status == "pending")) or 0
                ),
                # M2：轨迹并入 visit，按主活动标签聚合（爬山 X 次…）；M2 不设轨迹/里程卡
                "label_stats": [{"label": label, "count": int(count)} for label, count in label_rows],
            }
            trips = [
                _trip_dict(t)
                for t in s.scalars(
                    select(Trip).order_by(Trip.start_epoch.desc().nulls_last(), Trip.id.desc()).limit(10)
                ).all()
            ]
        return {"stats": stats, "lit_cities": self.list_cities(lit_only=True), "recent_trips": trips}

    # ---------- 交通段（M2 用之；轨迹已并入 visit，见 import-draft §7） ----------

    def create_leg(
        self,
        trip_id: int,
        from_text: str = "",
        to_text: str = "",
        mode: str = "其他",
        depart_local: str | None = None,
        arrive_local: str | None = None,
        tz: str = DEFAULT_TIMEZONE,
        note: str = "",
        sort_order: int = 0,
        price: float | None = None,
    ) -> dict[str, Any]:
        leg = TransportLeg(
            trip_id=trip_id,
            from_text=from_text,
            to_text=to_text,
            mode=mode,
            depart_local=to_local_iso(depart_local, tz),
            depart_tz=tz,
            depart_epoch=to_epoch(depart_local, tz),
            arrive_local=to_local_iso(arrive_local, tz),
            arrive_tz=tz,
            arrive_epoch=to_epoch(arrive_local, tz),
            note=note,
            sort_order=sort_order,
            price=price,
        )
        with self._session() as s:
            s.add(leg)
            s.commit()
            return _leg_dict(leg)

    def list_legs(self, trip_id: int) -> list[dict[str, Any]]:
        with self._session() as s:
            rows = s.scalars(select(TransportLeg).where(TransportLeg.trip_id == trip_id).order_by(TransportLeg.sort_order)).all()
            return [_leg_dict(leg) for leg in rows]

    def update_leg(self, leg_id: int, fields: dict[str, Any]) -> dict[str, Any]:
        """仅更新非 None 字段；出发/到达时刻 + tz 重算 epoch。"""
        allowed = {
            "from_text", "to_text", "mode", "depart_local", "arrive_local",
            "tz", "note", "sort_order", "price",
        }
        with self._session() as s:
            leg = s.get(TransportLeg, leg_id)
            if leg is None:
                raise ValueError(f"交通段不存在: {leg_id}")
            for key, value in fields.items():
                if key not in allowed or value is None:
                    continue
                if key in ("depart_local", "arrive_local"):
                    col = "depart" if key == "depart_local" else "arrive"
                    tz = fields.get("tz") or getattr(leg, f"{col}_tz")
                    setattr(leg, key, to_local_iso(value, tz))
                    setattr(leg, f"{col}_tz", tz)
                    setattr(leg, f"{col}_epoch", to_epoch(value, tz))
                elif key == "tz":
                    leg.depart_tz = value
                    leg.arrive_tz = value
                    leg.depart_epoch = to_epoch(leg.depart_local, value)
                    leg.arrive_epoch = to_epoch(leg.arrive_local, value)
                else:
                    setattr(leg, key, value)
            s.commit()
            return _leg_dict(leg)

    # ---------- 路书（M4，独立模块；ADR-0008） ----------

    def create_routebook(
        self,
        name: str,
        mode: str = "driving",
        points: list[dict[str, Any]] | None = None,
        stops: list[dict[str, Any]] | None = None,
        loop: bool = False,
        loop_center: str | None = None,
    ) -> dict[str, Any]:
        if mode not in _MODES:
            raise ValueError(f"未知模式: {mode}")
        norm_points = _norm_route_points(points)
        norm_stops = _norm_route_stops(stops)
        with self._session() as s:
            book = RouteBook(name=name, mode=mode, loop=loop, loop_center=loop_center)
            s.add(book)
            s.flush()
            for p in norm_points:
                s.add(RoutePoint(routebook_id=book.id, **p))
            for st in norm_stops:
                s.add(RouteStop(routebook_id=book.id, **st))
            s.commit()
            # 返回落库后的真实行（含 DB 分配的 id），与 get_routebook 形状一致
            points = _fetch_route_points(s, book.id)
            stops = _fetch_route_stops(s, book.id)
            return _routebook_dict(book, points, stops)

    def recalc_routebook(
        self, routebook_id: int, mode: str | None = None
    ) -> dict[str, Any]:
        """按当前途经点/模式重算线（S3，段级混合）。

        - mode 可选覆盖本次算路模式（不传则用 book 当前值）；传入且算路成功时**同步落库**。
          选路性格用默认首选（_ALT_PROFILES[0]），备选由 /planner/alternatives 生成。
        - 无路网图 → 报错（需安装区域路网包）。
        - **段级语义**：逐相邻途经点对——
          · 该对存在用户手绘段（manual_segments）→ 用手绘线，引擎不过问。
          · 否则引擎算路；**该段引擎不可达 → 保留两点直线**（用户自证可达，
            通常因地图未更新/数据缺口）。
          · 各段拼接为整条 LineString，手绘段距离按线自身求长，引擎段用路网真值。
        - 有坐标点不足 2 个 → 报错，不落库。
        - 手动里程（mileage_manual）不被重算吞掉。
        """
        with self._session() as s:
            book = s.get(RouteBook, routebook_id)
            if book is None:
                raise ValueError(f"路书不存在: {routebook_id}")
            points = _fetch_route_points(s, routebook_id)
            stops = _fetch_route_stops(s, routebook_id)
            # legacy 整条手绘覆盖（geometry_source=override）→ 仍拒重算，防 clobber；
            # 段级混合走 geometry_source=engine（手绘段单独存 manual_segments）。
            if book.geometry_source == "override":
                raise ValueError("当前为整条手绘覆盖线，重算不会覆盖；如需引擎线请先清除覆盖")
        eff_mode = mode or book.mode
        eff_profile = _ALT_PROFILES[0]
        pois = [
            (st["lat"], st["lng"]) for st in stops if st["lat"] is not None and st["lng"] is not None
        ]
        located = [p for p in points if p.get("lat") is not None and p.get("lng") is not None]
        # 取图：当前区域包覆盖则用它，跨区域则用/建走廊包（见 _ensure_graph）。
        graph = self._ensure_graph(located, eff_mode)
        # 仅保留仍落在此序列上的手绘段（途经点删改后 min/max 对可能不再相邻 → 丢弃）
        manual = _parse_manual_segments(book.manual_segments)
        coords, total_m, _ = _compute_segments(
            graph, located, manual, eff_mode, eff_profile, pois or None
        )
        line: dict[str, Any] = {"type": "LineString", "coordinates": coords}
        with self._session() as s:
            book = s.get(RouteBook, routebook_id)
            assert book is not None  # 上面已验存在
            book.geometry_source = "engine"
            book.geometry_json = json.dumps(line, ensure_ascii=False)
            if not book.mileage_manual:
                book.mileage_km = round(total_m / 1000.0, 1)
            # 预估骑行时间随线刷新（物理时间，与里程同源）
            book.duration_min = route_time_min(graph, coords, eff_mode)
            # 重算落库时同步记忆覆盖的 mode（避免参数漂移）
            if mode is not None:
                book.mode = eff_mode
            # 重算 = 几何必然变化 → 计算快照随之重算（此时 graph 就在手边，评分不另建图）
            self._refresh_routebook_stats(book)
            book.updated_epoch = _now_epoch()
            s.commit()
            points = _fetch_route_points(s, routebook_id)
            stops = _fetch_route_stops(s, routebook_id)
            return _routebook_dict(book, points, stops)

    def list_routebooks(self) -> list[dict[str, Any]]:
        with self._session() as s:
            rows = s.scalars(
                select(RouteBook).order_by(RouteBook.updated_epoch.desc(), RouteBook.id.desc())
            ).all()
            return [_routebook_header(b) for b in rows]

    def get_routebook(self, routebook_id: int) -> dict[str, Any] | None:
        with self._session() as s:
            book = s.get(RouteBook, routebook_id)
            if book is None:
                return None
            points = _fetch_route_points(s, routebook_id)
            stops = _fetch_route_stops(s, routebook_id)
            return _routebook_dict(book, points, stops)

    def update_routebook(self, routebook_id: int, fields: dict[str, Any]) -> dict[str, Any]:
        allowed = {
            "name", "mode", "mileage_km", "mileage_manual", "duration_min",
            "geometry_source", "geometry_json", "manual_segments",
            "loop", "loop_center",
        }
        with self._session() as s:
            book = s.get(RouteBook, routebook_id)
            if book is None:
                raise ValueError(f"路书不存在: {routebook_id}")
            if "mode" in fields and fields["mode"] is not None:
                if fields["mode"] not in _MODES:
                    raise ValueError(f"未知模式: {fields['mode']}")
            if "geometry_source" in fields and fields["geometry_source"] is not None:
                if fields["geometry_source"] not in ("engine", "override"):
                    raise ValueError(f"未知几何来源: {fields['geometry_source']}")
            prev_geometry_json = book.geometry_json  # 快照是否重算的判据（见下方）
            for key, value in fields.items():
                if key in allowed and value is not None:
                    setattr(book, key, value)
            if "mileage_km" in fields and "mileage_manual" not in fields:
                # 显式给出里程即视为手动值（真值重算时不吞掉，见 S4）；
                # 导入还原时可显式带 mileage_manual，精确复原
                book.mileage_manual = fields["mileage_km"] is not None
            if "points" in fields and fields["points"] is not None:
                _replace_route_points(s, routebook_id, _norm_route_points(fields["points"]))
            if "stops" in fields and fields["stops"] is not None:
                _replace_route_stops(s, routebook_id, _norm_route_stops(fields["stops"]))
            # 计算快照：几何真的变了（新串 ≠ 旧串）才重算——保存每回都带 geometry_json，
            # 没改线就不必再花 DEM 采样/评分的钱。
            if "geometry_json" in fields and fields["geometry_json"] != prev_geometry_json:
                self._refresh_routebook_stats(book)
            book.updated_epoch = _now_epoch()
            s.commit()
            points = _fetch_route_points(s, routebook_id)
            stops = _fetch_route_stops(s, routebook_id)
            return _routebook_dict(book, points, stops)

    def alternate_routes(
        self,
        routebook_id: int,
        mode: str | None = None,
        count: int = 3,
    ) -> list[dict[str, Any]]:
        """生成 N 条备选路线（按性格 profile 各算一条，允许共用路段）。

        - 每条性格（省时/顺直/绿道连续，见 routing._ALT_PROFILES）各算一条，只在性格
          不同处自然分叉；不做"已用边惩罚"。
        - **不落库**：仅返回 [{line, distance_km, time_min}] 供前端预览；用户点选后由
          前端显式落库（采用≠锁定，重算会回到首选性格）。
        - 与 recalc 同 guard：override 书 / 无路网图 → ValueError。
        - 手绘段（manual_segments）各候选恒定。
        """
        with self._session() as s:
            book = s.get(RouteBook, routebook_id)
            if book is None:
                raise ValueError(f"路书不存在: {routebook_id}")
            points = _fetch_route_points(s, routebook_id)
            stops = _fetch_route_stops(s, routebook_id)
            if book.geometry_source == "override":
                raise ValueError("当前为整条手绘覆盖线，不能生成备选；如需引擎线请先清除覆盖")
            eff_mode = mode or book.mode
            eff_profile = _ALT_PROFILES[0]
        graph = self._ensure_graph(points, eff_mode)
        pois = [
            (st["lat"], st["lng"]) for st in stops if st["lat"] is not None and st["lng"] is not None
        ]
        located = [p for p in points if p.get("lat") is not None and p.get("lng") is not None]
        manual = _parse_manual_segments(book.manual_segments)
        cands = _compute_candidates(
            graph, located, manual, eff_mode, eff_profile, pois or None, count
        )
        self._mark_candidate_extras(cands, graph, eff_mode)
        return cands

    def _ensure_graph(
        self, points: list | None = None, mode: str = "driving", *, loop: dict | None = None
    ) -> RoutingGraph:
        """加载并缓存路网图；无图抛清晰错误（规划/备选共用）。

        给了 ``points`` 时按起终点走廊取图：当前图覆盖则用它，否则用/建**走廊图**
        （见 ``_graph_for_points``）。``loop`` 非空时按环线走廊取（单锚点也能建）。
        """
        if points or loop:
            g = self._graph_for_points(points or [], mode, loop=loop)
            if g is not None:
                return g
        if self._routing_graph is None:
            raise ValueError("无可用路网图（本地无覆盖该区域的 PBF，请在设置页下载对应省份 PBF）")
        return self._routing_graph

    def _graph_for_points(
        self, points: list, mode: str = "driving", *, loop: dict | None = None
    ) -> RoutingGraph | None:
        """按起终点（或环线）走廊取图；确实取不到时返回 None（调用方回退到当前图）。"""
        from .corridor import loop_bbox

        pts = [
            (float(p["lat"]), float(p["lng"]))
            for p in points
            if p.get("lat") is not None and p.get("lng") is not None
        ]
        cur = self._routing_graph  # 进程内缓存；不落盘、不读盘

        if loop is not None:
            # 环线：锚点(+环绕中心)必须落在当前走廊内
            if self._corridor_hit(_request_points(points, loop),
                                  need=loop_bbox(loop["anchor"], loop["radius_km"])):
                return cur  # 命中缓存 → 图与其 POI 都保持原样
            return self._adopt_corridor(self._ensure_corridor_graph(pts, mode, loop=loop))

        if not pts:
            return None
        if len(pts) == 1:
            # 单点（如 /nearest-road 点击）：以其为中心建固定小框走廊（不收敛）。
            from .corridor import buffer_km_for, corridor_bbox

            need = corridor_bbox(pts, buffer_km_for(pts))
            if self._corridor_hit(pts, need=need):
                return cur
            return self._adopt_corridor(self._ensure_corridor_graph(pts, mode, fixed_bbox=need))

        if self._corridor_hit(pts, need=_pts_bbox(pts)):
            return cur
        return self._adopt_corridor(self._ensure_corridor_graph(pts, mode))

    def _adopt_corridor(
        self, built: tuple[RoutingGraph, PoiSidecar | None, dict] | None
    ) -> RoutingGraph | None:
        """采纳一次走廊建图的产物——**图、其 POI 侧车、产出它的走廊几何**三者一起换。

        建不出（`built is None`）时**保留原来那一组**：宁可继续用旧的，也不能出现
        「新图配旧侧车」——那份侧车是按另一条走廊抽的，会给出与图不符的风景分。走廊几何
        同理：留着它才能回答"当前这张图到底覆盖哪一片"，而不是只知道它的外接矩形。
        """
        if built is not None:
            self._routing_graph, self._poi_sidecar, self._corridor_shape = built
        return self._routing_graph

    def _plan_loop(self, graph: RoutingGraph, loop: dict) -> list[dict[str, Any]]:
        """在给定图上规划环线候选（**不取图**，供 loop_draft 与走廊收敛共用）。

        环绕中心 → `plan_enclosing_loop`（空则回退）；否则 → `plan_loop_candidates`。
        """
        anchor = loop["anchor"]
        center = loop.get("center")
        mode = loop.get("mode", "driving")
        if center is not None:
            res = plan_enclosing_loop(
                graph, center[0], center[1], mode=mode,
                anchor_lat=anchor[0], anchor_lng=anchor[1],
                min_perimeter_km=0.5, max_perimeter_km=loop["max_perimeter_km"],
                max_candidates=loop.get("max_candidates", 4),
            )
            if res:
                return res
        return plan_loop_candidates(
            graph, anchor[0], anchor[1], mode=mode,
            min_perimeter_km=loop.get("min_perimeter_km", 10.0),
            max_perimeter_km=loop["max_perimeter_km"],
            max_candidates=loop.get("max_candidates", 4),
        )

    def _ensure_corridor_graph(
        self,
        pts: list[tuple[float, float]],
        mode: str,
        *,
        loop: dict | None = None,
        fixed_bbox: tuple[float, float, float, float] | None = None,
    ) -> tuple[RoutingGraph, PoiSidecar | None, dict] | None:
        """起终点（或环线/单点）走廊不在当前图内时，用本地 PBF 建**内存**走廊图（单张无缝图）。

        返回 ``(图, POI 侧车或 None, 走廊几何)``——侧车是建图子进程从**同一张裁片**上顺手
        抽的（见 ``packbuild.build_graph_subprocess``），供骑行质量评分的风景维度；抽取失败
        只让侧车为 None，不影响图。**三者必须一起用**（见 ``_adopt_corridor``）：走廊几何
        是"这张图到底覆盖哪一片"的唯一答案，丢了下一次缓存判定就只能退化看外接矩形。
        无本地 PBF / 建图失败 → None（调用方回退当前图，不阻塞规划）。

        裁剪用**多边形走廊带**而非外接矩形（斜向走廊矩形冗余可达 2–3 倍）；收敛循环只把
        框交给我们，故每轮由框反解出 buffer/radius（见 ``corridor.buffer_from_bbox``）。
        """
        from . import pbfstore
        from .corridor import (
            adaptive_corridor,
            buffer_from_bbox,
            buffer_km_for,
            corridor_bbox,
            line_corridor,
            loop_bbox,
            loop_corridor,
            radius_from_bbox,
        )
        from .packbuild import build_graph_subprocess

        if fixed_bbox is not None:
            swne = fixed_bbox
            anchor = radius_km = None
        elif loop is not None:
            anchor = loop["anchor"]
            radius_km = loop["radius_km"]
            swne = loop_bbox(anchor, radius_km)
        else:
            swne = corridor_bbox(pts, buffer_km_for(pts))
            anchor = radius_km = None
        # 建图互斥 + **锁内复查**：调用方（`_graph_for_points`）是在进这里之前判的缓存，
        # 排队期间预热任务/另一个请求完全可能把同一条走廊建好并挂上。不复查就会拿旧判断
        # 再建一遍——实测 openRb 并发时规划 20.7s，而"预热完成后再规划"只要 3.2s，
        # 多出来的 17s 就是这一次白建。锁内再看一眼，命中就直接复用。
        # 注：`_BUILD_LOCK`（packbuild 内）另行保证子进程与 osmium 工作目录不并发，
        # 两把锁的获取顺序恒为 store → packbuild，不会死锁。
        with _CORRIDOR_BUILD_LOCK:
            if self._corridor_already_covered(pts, loop, fixed_bbox, swne):
                assert self._routing_graph is not None
                return self._routing_graph, self._poi_sidecar, self._corridor_shape
            return self._ensure_corridor_graph_locked(
                pts, mode, loop=loop, swne=swne, anchor=anchor, radius_km=radius_km,
                fixed_bbox=fixed_bbox,
            )

    def _corridor_already_covered(
        self,
        pts: list[tuple[float, float]],
        loop: dict | None,
        fixed_bbox: tuple[float, float, float, float] | None,
        swne: tuple[float, float, float, float],
    ) -> bool:
        """锁内复查：当前内存图是否已经能罩住这次请求的走廊（罩得住就别再建）。"""
        if self._routing_graph is None or self._corridor_shape is None:
            return False
        # 环线：`_request_points` 只看 loop（锚点+环绕中心），points 传空即可——别把
        # 这里的 (lat,lng) 元组喂进去，它按 dict 取值（`p["lat"]`）会直接抛。
        if loop is not None:
            return self._corridor_hit(_request_points([], loop), need=swne)
        return self._corridor_hit(pts, need=swne)

    def _ensure_corridor_graph_locked(
        self,
        pts: list[tuple[float, float]],
        mode: str,
        *,
        loop: dict | None,
        swne: tuple[float, float, float, float],
        anchor: tuple[float, float] | None,
        radius_km: float | None,
        fixed_bbox: tuple[float, float, float, float] | None,
    ) -> tuple[RoutingGraph, PoiSidecar | None, dict] | None:
        """`_ensure_corridor_graph` 的锁内主体（锁由调用方持有）。"""
        from . import pbfstore
        from .corridor import (
            adaptive_corridor,
            buffer_from_bbox,
            line_corridor,
            loop_corridor,
            radius_from_bbox,
        )
        from .packbuild import build_graph_subprocess

        pbfs = pbfstore.covers(self.root, swne)
        if not pbfs:
            return None
        workdir = self.root / "tmp" / "osmium"
        start = [{"lat": la, "lng": ln} for la, ln in pts]

        # `adaptive_corridor` 的 build 回调契约是 `(bbox) -> RoutingGraph`，侧车与走廊几何
        # 没法从返回值里出去，用闭包变量捎带。**每次调用都整体赋值**——保证它们始终与最后
        # 一次 `_build` 返回的那张图配对：若中途某轮抽取失败，宁可没有侧车，也不能把上一轮
        # （另一条走廊）的侧车/几何配给这一轮的图。
        built_poi: PoiSidecar | None = None
        built_shape: dict | None = None

        def _build(bb: tuple[float, float, float, float]) -> RoutingGraph:
            nonlocal built_poi, built_shape
            py = (bb[1], bb[0], bb[3], bb[2])  # (s,w,n,e) → pyrosm (minlon,minlat,maxlon,maxlat)
            # 收敛每轮只给框，这里反解出这一轮的 buffer/radius，凑成带状裁剪的描述。
            built_shape = (
                loop_corridor(loop["anchor"], radius_from_bbox(bb))
                if loop is not None
                else line_corridor(pts, buffer_from_bbox(pts, bb))
            )
            # 子进程建图：把 pandas/pyrosm 的内存峰值隔离出去，退出即归还 OS。
            # 侧车与图同批复用同一张裁片产出，故必须一起带回来。
            graph, built_poi = build_graph_subprocess(
                pbfs, bbox=py, workdir=workdir, corridor=built_shape
            )
            return graph

        if fixed_bbox is not None:  # 单点：固定框，建一次即可，不收敛
            try:
                graph = _build(swne)
            except Exception:  # noqa: BLE001
                return None
            assert built_shape is not None  # _build 成功返回就一定会赋上
            return graph, built_poi, built_shape

        def _plan(g: RoutingGraph) -> tuple[bool, list[tuple[float, float]]]:
            if loop is not None:
                cands = self._plan_loop(g, loop)
                if not cands:
                    return False, []
                ring = cands[0]["line"]["coordinates"]
                return True, [(c[1], c[0]) for c in ring]
            res = plan_route(g, start, mode=mode)
            if res is None:
                return False, []
            return True, [(c[1], c[0]) for c in res["line"]["coordinates"]]

        try:
            graph, _bbox, _marker = adaptive_corridor(
                pts, _build, _plan, is_loop=loop is not None, anchor=anchor,
                radius_km=radius_km, max_rounds=2,
            )
        except Exception:  # noqa: BLE001 - 建走廊失败不阻塞规划（回退当前图）
            return None
        assert built_shape is not None  # 跑过至少一轮 _build（max_rounds≥1）就一定有
        return graph, built_poi, built_shape

    def plan_draft(
        self,
        points: list[dict[str, Any]],
        stops: list[dict[str, Any]] | None,
        manual_raw: str | None,
        mode: str = "driving",
    ) -> dict[str, Any]:
        """无状态规划：按传入途经点/停靠/手绘段算一条引擎线（草稿与已存在共用，不落库）。

        Returns: {"line": LineString([lng,lat]), "distance_km", "time_min"}
        """
        norm_points = _norm_route_points(points)
        graph = self._ensure_graph(norm_points, mode)
        norm_stops = _norm_route_stops(stops)
        pois = [
            (st["lat"], st["lng"]) for st in norm_stops if st["lat"] is not None and st["lng"] is not None
        ]
        located = [p for p in norm_points if p.get("lat") is not None and p.get("lng") is not None]
        manual = _parse_manual_segments(manual_raw)
        coords, total_m, _ = _compute_segments(
            graph, located, manual, mode, _ALT_PROFILES[0], pois or None
        )
        return {
            "line": {"type": "LineString", "coordinates": coords},
            "distance_km": round(total_m / 1000.0, 1),
            "time_min": route_time_min(graph, coords, mode),
        }

    def plan_draft_alternatives(
        self,
        points: list[dict[str, Any]],
        stops: list[dict[str, Any]] | None,
        manual_raw: str | None,
        mode: str = "driving",
        count: int = 3,
    ) -> list[dict[str, Any]]:
        """无状态备选（草稿与已存在共用，不落库）。返回 [{line, distance_km, time_min}]。"""
        norm_points = _norm_route_points(points)
        graph = self._ensure_graph(norm_points, mode)
        norm_stops = _norm_route_stops(stops)
        pois = [
            (st["lat"], st["lng"]) for st in norm_stops if st["lat"] is not None and st["lng"] is not None
        ]
        located = [p for p in norm_points if p.get("lat") is not None and p.get("lng") is not None]
        manual = _parse_manual_segments(manual_raw)
        cands = _compute_candidates(graph, located, manual, mode, _ALT_PROFILES[0], pois or None, count)
        self._mark_candidate_extras(cands, graph, mode)
        return cands

    def _mark_candidate_extras(
        self, cands: list[dict[str, Any]], graph: RoutingGraph, mode: str
    ) -> None:
        """给每条候选线挂「沿途关键点」+「骑行质量星级」——规划一次就全部定死，
        前端切换备选零请求秒换标注与星级。

        图与侧车此刻都已在手边（同一请求里建的，见 `_key_landmarks_for` 的成对说明），
        纯计算不加网络；任何异常都只让那一项缺省，绝不阻塞规划主流程。

        星级**不带海拔**（`score_route` 的 elevation 可选）：海拔只以"爬升 >10 m/km"的
        惩罚进入舒适度维度（见 `score_comfort`），绝大多数路线罚 0、与剖面端点结果一致；
        真·爬坡线的这一项稍乐观，剖面端点回来会以带海拔的重算值覆盖（前端后到者优先）。
        """
        side = self._poi()
        want_quality = mode == "cycling"  # 星级是骑行评分口径，其它模式不算
        for c in cands:
            coords = ((c.get("line") or {}).get("coordinates")) or []
            try:
                c["landmarks"] = key_landmarks(coords, graph, side) if len(coords) >= 2 else []
            except Exception:  # noqa: BLE001 - 标注是锦上添花
                c["landmarks"] = []
            if not want_quality or len(coords) < 2:
                continue
            try:
                c["quality"] = score_route(graph, coords, side)
            except Exception:  # noqa: BLE001 - 星级是锦上添花
                pass

    def profile_from_line(
        self, line: dict[str, Any] | None, *, landmarks: bool = True
    ) -> dict[str, Any]:
        """按一条 GeoJSON LineString 算海拔剖面 + 爬坡单元（草稿与已存在共用，不落库）。

        附带骑行质量评分 ``quality``（见 quality.py）；评分任何异常都只略过、不阻塞剖面。

        ``landmarks=False``：**跳过**沿途关键点计算。现在标签主要随规划候选返回
        （见 ``_mark_candidate_extras``）/ 随快照落库，前端已有标签时就别再算一遍
        （key_roads + key_spots 在长路线上不便宜）。仍保留 True 作兜底：手绘覆盖线、
        旧数据没有别处的标签来源时走这里。
        """
        coords = ((line or {}).get("coordinates")) or []
        result = _elevation_profile_from_coords(coords, dem.cache_dir(self.root))
        result["quality"] = self._quality_for(coords, result)
        # 沿途关键点（主要街道 + 地标景点）供地图标注。放在 quality **之后**：
        # 它依赖"图与其 POI 侧车已就位"，而 `_quality_for` 里的 `_ensure_graph` 正好是
        # 触发建图/配侧车的那一步（见 `_key_landmarks_for` 的注释）。
        if landmarks:
            result["landmarks"] = self._key_landmarks_for(coords)
        return result

    def _quality_for(self, coords: list, elevation: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """算质量评分（需路网包）；无图 / 任何异常 → None（不阻塞调用方）。"""
        if not coords:
            return None
        try:
            # 沿路线的点 → 按起终点走廊取图（跨区域则用/建走廊包）
            pts = [{"lat": c[1], "lng": c[0]} for c in coords]
            graph = self._ensure_graph(pts, "cycling")
            return score_route(graph, coords, self._poi(), elevation=elevation)
        except Exception:  # noqa: BLE001 - 评分失败绝不影响规划/剖面主流程
            return None

    def _key_landmarks_for(self, coords: list) -> list[dict[str, Any]]:
        """沿途关键点（主要街道段 + 地标景点）；无图/无侧车/任何异常 → ``[]``。

        **必须自己先 `_ensure_graph`**，且要在 `_quality_for` 之后调用：`_adopt_corridor`
        把图与其 POI 侧车**成对**替换，先读 `_poi()` 再取图会拿到上一条走廊的侧车，标出
        与这条路线无关的街道/景点（还不报错，很难发现）。同理别省这一步去赌"侧车已就绪"
        ——`/nearest-road`、`segments_metrics` 等路径都可能刚把这对换掉。

        返回 ``[]`` 而不是 ``None``：前端拿到就往地图上放，不必再判空。
        """
        if len(coords) < 2:
            return []
        try:
            pts = [{"lat": c[1], "lng": c[0]} for c in coords]
            graph = self._ensure_graph(pts, "cycling")
            return key_landmarks(coords, graph, self._poi())
        except Exception:  # noqa: BLE001 - 标注是锦上添花，绝不影响剖面/评分主流程
            return []

    def routebook_quality(self, routebook_id: int) -> dict[str, Any]:
        """已存在路书的质量评分（GET /routebooks/{id}/quality）。"""
        book = self.get_routebook(routebook_id)
        if book is None:
            raise ValueError(f"路书不存在: {routebook_id}")
        coords = (((book.get("geometry") or {}).get("geojson")) or {}).get("coordinates") or []
        if len(coords) < 2:
            raise ValueError("路书无有效几何，无法评分")
        elev = _elevation_profile_from_coords(coords, dem.cache_dir(self.root))
        q = self._quality_for(coords, elev)
        if q is None:
            raise ValueError("无路网包，无法评分（请先构建/载入区域路网包）")
        return q

    def _compute_routebook_stats(self, book: RouteBook) -> dict[str, Any]:
        """按当前几何算计算快照（elevation + 骑行 quality；尽力而为，内部不抛错）。

        - elevation：**只读本地 DEM 缓存**（``dem_cache``；allow_online=False——保存动作
          绝不能悄悄出网）。编辑器打开路书时已按走廊预热过同一份缓存，故保存通常命中 →
          剖面随保存落库、列表零请求秒出。缓存无覆盖 → None（不按距离粗算难度）。
        - quality：只对骑行书算（展示口径就是骑行评分），复用 `_quality_for`
          （无路网包/任何异常 → None，不阻塞）。
        """
        stats: dict[str, Any] = {"computed_epoch": _now_epoch()}
        coords: list[list[float]] = []
        try:
            geo = _parse_geojson(book.geometry_json)
            coords = list((geo or {}).get("coordinates") or [])
        except Exception:  # noqa: BLE001 - 坏几何 → 空快照
            coords = []
        if len(coords) >= 2:
            try:
                prof = _elevation_profile_from_coords(
                    coords, dem.cache_dir(self.root), allow_online=False
                )
                if _profile_coverage(prof["profile"]) >= _PROFILE_COVERAGE_MIN:
                    stats["elevation"] = prof
            except Exception:  # noqa: BLE001 - 无高程不阻塞
                pass
            if book.mode == "cycling":
                stats["quality"] = self._quality_for(coords, stats.get("elevation"))
            # 沿途关键点快照：预览页/再次打开时零请求秒出标注。
            stats["landmarks"] = self._stats_landmarks(coords)
        return stats

    def _stats_landmarks(self, coords: list) -> list[dict[str, Any]]:
        """快照版沿途关键点。**只在图已就绪时算**（编辑会话里规划/剖面用同一张图，
        保存时图必然在内存）——绝不在保存路径上现建走廊图，避免保存变慢/出网。"""
        if len(coords) < 2:
            return []
        try:
            pts = [{"lat": c[1], "lng": c[0]} for c in coords]
            if not self.graph_ready_for(pts):
                return []
            return self._key_landmarks_for(coords)
        except Exception:  # noqa: BLE001 - 快照是锦上添花
            return []

    def _refresh_routebook_stats(self, book: RouteBook) -> None:
        """几何变化后重算并落 stats_json；任何失败 → 置 None，绝不让保存挂掉。"""
        try:
            book.stats_json = json.dumps(self._compute_routebook_stats(book), ensure_ascii=False)
        except Exception:  # noqa: BLE001 - 快照是锦上添花
            book.stats_json = None

    def set_routebook_elevation(self, routebook_id: int, elevation: dict[str, Any]) -> None:
        """把算出的海拔剖面写穿进 stats_json（只并 ``elevation`` 键，不碰 quality/landmarks）。

        查看端点现场（在线兜底）算出剖面后调用：下次列表/详情/剖面端点直接吃快照，零请求秒出。
        任何失败静默——写穿是缓存优化，绝不能把查看请求带崩。
        """
        try:
            with self._session() as s:
                book = s.get(RouteBook, routebook_id)
                if book is None:
                    return
                stats = _parse_stats(book.stats_json) or {}
                stats["elevation"] = elevation
                book.stats_json = json.dumps(stats, ensure_ascii=False)
                s.commit()
        except Exception:  # noqa: BLE001 - 写穿失败不影响本次返回
            pass

    def loop_draft(
        self,
        anchor: dict[str, Any],
        waypoints: list[dict[str, Any]] | None,
        stops: list[dict[str, Any]] | None,
        manual_raw: str | None,
        mode: str = "driving",
        center: dict[str, Any] | None = None,
        min_perimeter_km: float = 10.0,
        max_perimeter_km: float = 160.0,
        max_candidates: int = 4,
    ) -> list[dict[str, Any]]:
        """环线规划（草稿与已存在共用，不落库）：锚点(+可选环绕中心/途经点) → 闭合环候选列表。

        - **环绕中心**（给 `center` 且带坐标）：找**包围该中心点的最小路网环**（绕景区/环湖），
          起点取环上离锚点最近的节点；忽略途经点（`plan_enclosing_loop`）。
        - **有途经点**：按「锚点 → 途经点… → 锚点」闭合链走路网（`_compute_segments`），
          单条候选（早期闭环冋归）。
        - **无途经点**：多源 BFS 从锚点邻居收割 小/中/大 环候选（≥min ≤max，≤max_candidates）。

        Returns: [{line, distance_km, time_min}]（闭合 LineString）；无环 → []。
        """
        # 锚点 + 途经点统一 norm（seq 连续），锚点必在首
        chain_points = _norm_route_points([anchor] + (waypoints or []))
        if chain_points[0].get("lat") is None or chain_points[0].get("lng") is None:
            raise ValueError("环线锚点需要有坐标")
        anchor_pt = (chain_points[0]["lat"], chain_points[0]["lng"])
        center_pt = (
            (center["lat"], center["lng"])
            if center is not None and center.get("lat") is not None and center.get("lng") is not None
            else None
        )
        located_pts = [
            (p["lat"], p["lng"]) for p in chain_points if p.get("lat") is not None and p.get("lng") is not None
        ]
        loop = {
            "anchor": anchor_pt,
            "center": center_pt,
            "mode": mode,
            "radius_km": _loop_radius_km(
                anchor_pt, located_pts + ([center_pt] if center_pt else []), max_perimeter_km
            ),
            "min_perimeter_km": min_perimeter_km,
            "max_perimeter_km": max_perimeter_km,
            "max_candidates": max_candidates,
        }
        graph = self._ensure_graph(chain_points, mode, loop=loop)
        # 环绕中心模式：找包围 center 的最小环，起点切到环上离锚点最近处
        if center is not None and center.get("lat") is not None and center.get("lng") is not None:
            enclosing = plan_enclosing_loop(
                graph,
                center["lat"],
                center["lng"],
                mode=mode,
                anchor_lat=chain_points[0]["lat"],
                anchor_lng=chain_points[0]["lng"],
                # 环绕取"最小包围环"：不套用 10km 现成环下限（小景区/公园环 <10km 也要能出），
                # 只用 0.5km 过滤退化碎环。
                min_perimeter_km=0.5,
                max_perimeter_km=max_perimeter_km,
                max_candidates=max_candidates,
            )
            if enclosing:
                self._mark_candidate_extras(enclosing, graph, mode)
                return enclosing
            # 落空（该模式路网里没有包围中心点的闭环，如湖心处路网成树/环湖路缺口）：
            # 不空手而归，退回下面的"过锚点现成环"逻辑，能出就出。
        located = [p for p in chain_points if p.get("lat") is not None and p.get("lng") is not None]
        if len(located) >= 2:
            # 途经点模式：闭合链兜底（最后一段由"末途经→锚点"沿路网闭合）
            norm_stops = _norm_route_stops(stops)
            pois = [
                (st["lat"], st["lng"]) for st in norm_stops if st["lat"] is not None and st["lng"] is not None
            ]
            manual = _parse_manual_segments(manual_raw)
            chain = located + [located[0]]
            coords, total_m, _ = _compute_segments(
                graph, chain, manual, mode, _ALT_PROFILES[0], pois or None
            )
            closed_chain = [
                {
                    "line": {"type": "LineString", "coordinates": coords},
                    "distance_km": round(total_m / 1000.0, 1),
                    "time_min": route_time_min(graph, coords, mode),
                }
            ]
            self._mark_candidate_extras(closed_chain, graph, mode)
            return closed_chain
        # 无途经点 → 多源 BFS 环收割（现成环检测）
        loops = plan_loop_candidates(
            graph,
            chain_points[0]["lat"],
            chain_points[0]["lng"],
            mode=mode,
            min_perimeter_km=min_perimeter_km,
            max_perimeter_km=max_perimeter_km,
            max_candidates=max_candidates,
        )
        self._mark_candidate_extras(loops, graph, mode)
        return loops

    def export_routebook_gpx(self, routebook_id: int) -> str:
        """路书 → GPX 1.1 `<rte>` 文本（S5/S6，供浏览器下载）。"""
        book = self.get_routebook(routebook_id)
        if book is None:
            raise ValueError(f"路书不存在: {routebook_id}")
        return routebook_to_gpx(book["name"], book["points"])

    
    def duplicate_routebook(self, routebook_id: int) -> dict[str, Any]:
        """复制路书为新的一本（新 id，原名 + "副本"），不改原件。

        点名/坐标/停靠/几何/里程/环线/选路微调原样带过（换起终点改路线即"基于此新建"）。
        """
        src = self.get_routebook(routebook_id)
        if src is None:
            raise ValueError(f"路书不存在: {routebook_id}")
        loop_center = src.get("loop_center")  # 已解析对象 → 落库需转回 raw JSON 串
        book = self.create_routebook(
            f"{src['name']} 副本",
            mode=src["mode"],
            points=src["points"],
            stops=src["stops"],
            loop=bool(src.get("loop")),
            loop_center=json.dumps(loop_center, ensure_ascii=False) if loop_center else None,
        )
        geometry = src.get("geometry") or {}
        fields: dict[str, Any] = {}
        if geometry.get("geojson") is not None:
            fields["geometry_json"] = json.dumps(geometry["geojson"], ensure_ascii=False)
            fields["geometry_source"] = geometry.get("source") or "engine"
        if src.get("mileage_km") is not None:
            fields["mileage_km"] = src["mileage_km"]
            fields["mileage_manual"] = bool(src.get("mileage_manual"))
        if src.get("duration_min") is not None:
            fields["duration_min"] = src["duration_min"]
        if src.get("manual_segments"):
            fields["manual_segments"] = json.dumps(src["manual_segments"], ensure_ascii=False)
        if not fields:
            return book
        return self.update_routebook(book["id"], fields)

    def delete_routebook(self, routebook_id: int) -> None:
        with self._session() as s:
            book = s.get(RouteBook, routebook_id)
            if book is None:
                raise ValueError(f"路书不存在: {routebook_id}")
            s.delete(book)  # 途经点/停靠由 FK ON DELETE CASCADE 级联清理
            s.commit()

    # ---------- 备份 ----------

    def export_to(self, dest: Path) -> Path:
        return backup.export_archive(self.root, dest)

    def restore_from(self, zip_path: Path) -> dict[str, object]:
        self._engine.dispose()
        result = backup.restore_archive(self.root, zip_path)
        self._reconnect()
        return result


def _trip_dict(t: Trip) -> dict[str, Any]:
    return {
        "id": t.id,
        "name": t.name,
        "note": t.note,
        "start": {"local": t.start_local, "tz": t.start_tz, "epoch": t.start_epoch},
        "end": {"local": t.end_local, "tz": t.end_tz, "epoch": t.end_epoch},
        "tags": _parse_tags(t.tags),
        "created_epoch": t.created_epoch,
        "updated_epoch": t.updated_epoch,
    }


def _seg_key(a: dict[str, Any], b: dict[str, Any]) -> str:
    """相邻途经点对的稳定 key：按点序（seq）排序组合（对序无关）。

    用 seq（全点数组下标）而非 DB id：id 在草稿→保存、保存→保存时不稳定（后端每次
    重建），seq 由 _norm_route_points 按数组序稳定赋值，前后端经 payload 保序一致。
    """
    a_seq, b_seq = a["seq"], b["seq"]
    lo, hi = (a_seq, b_seq) if a_seq <= b_seq else (b_seq, a_seq)
    return f"{lo}:{hi}"




def _coords_total_km(coords: list[list[float]]) -> float:
    """折线（[[lng,lat],...]）总长(km)。"""
    total = 0.0
    for i in range(1, len(coords)):
        a, b = coords[i - 1], coords[i]
        total += haversine_km(a[1], a[0], b[1], b[0])
    return total


def _online_profile(coords: list[list[float]]) -> list[dict[str, Any]]:
    """在线匿名高程（OpenTopo SRTM90m）剖面：0.4km 重采样、≤96 点。

    96 点是 OpenTopoData 公开集 100 locations/请求的上限；无网/失败 → ele 全 None（键仍在）。
    """
    pts: list[tuple[float, float]] = [(c[1], c[0]) for c in coords]  # (lat,lng)
    cum = [0.0]
    for i in range(1, len(pts)):
        cum.append(cum[-1] + haversine_km(pts[i - 1][0], pts[i - 1][1], pts[i][0], pts[i][1]))
    SAMPLING_KM = 0.4
    idxs = [0]
    target = SAMPLING_KM
    for i in range(1, len(pts) - 1):
        if cum[i] >= target and i > idxs[-1]:
            idxs.append(i)
            target += SAMPLING_KM
    if idxs[-1] != len(pts) - 1:
        idxs.append(len(pts) - 1)
    if len(idxs) > 96:
        step = len(idxs) // 96
        idxs = idxs[::step]
        if idxs[-1] != len(pts) - 1:
            idxs.append(len(pts) - 1)
    sample = [pts[i] for i in idxs]
    eles: list[float | None] | None = None
    try:
        import asyncio

        from .geocode import fetch_elevations

        eles = asyncio.run(fetch_elevations(sample))
    except Exception:
        eles = None
    return [
        {"d_km": round(cum[i], 1), "ele": (eles[k] if eles is not None else None)}
        for k, i in enumerate(idxs)
    ]


def _median_step_km(d: list[float]) -> float:
    """剖面相邻点间距的中位数(km)——用于把「窗口米数」换算成点数。"""
    diffs = sorted(d[i] - d[i - 1] for i in range(1, len(d)) if d[i] > d[i - 1])
    return diffs[len(diffs) // 2] if diffs else 0.0


def _odd(n: int) -> int:
    n = max(1, int(n))
    return n if n % 2 == 1 else n + 1


# 本地缓存剖面需覆盖 ≥ 这个比例的采样点才算"完整"，否则回落在线。
# 本地缓存是**稀疏 LRU**（只存看过的区域），部分覆盖会低估爬升/画断线——比 0.9 低的
# 一律当"没覆盖"（保存路径宁可不落库，查看路径走在线点高程）。
_PROFILE_COVERAGE_MIN = 0.9


def _profile_coverage(profile: list[dict[str, Any]]) -> float:
    """剖面的有效高程覆盖率（0..1）；空剖面 → 0。"""
    if not profile:
        return 0.0
    return sum(1 for p in profile if p["ele"] is not None) / len(profile)


def _elevation_profile_from_coords(
    coords: list[list[float]], dem_dir: Any = None, allow_online: bool = True
) -> dict[str, Any]:
    """按一条 LineString 坐标（[lng,lat]）算海拔剖面 + 爬坡单元（草稿与已存通用）。

    - 采样优先**本地 DEM 缓存**（``dem_dir`` = ``dem_cache``；~100m 重采样 + ~500m 箱型
      平滑）——但要求覆盖率 ≥ ``_PROFILE_COVERAGE_MIN``（稀疏缓存只盖一段时不能算数）。
    - 本地不足则回落在线点高程 open-meteo（0.4km / ≤96 点）。采样失败 → ele 全 None。
    - ``allow_online=False``（保存路径的 stats 快照用）：绝不联网，本地不足就只有
      空剖面（ele=None），调用方按"无高程"处理。
    - climbs：连续上升段（谷→峰）检测出的爬坡单元（无有效高程/有缺口 → 空）。
    Returns: {"profile":[{d_km,ele}], "climbs":[...], "total_km", "ascent_m|None",
              "avg_slope_pct|None", "max_slope_pct|None", "difficulty"}
    """
    if len(coords) < 2:
        raise ValueError("有坐标点不足 2 个，无法生成剖面")
    from .slope import box_smooth, detect_climbs, route_profile

    profile: list[dict[str, Any]] | None = None
    if dem_dir is not None and Path(dem_dir).exists():
        local_prof = route_profile(coords, Path(dem_dir), step_m=100.0)
        if _profile_coverage(local_prof) >= _PROFILE_COVERAGE_MIN:
            profile = local_prof
    if profile is None:
        if not allow_online:
            # 本地 DEM 无覆盖且不许联网：给最小占位剖面（ele 全 None），语义 = "无高程"
            profile = [{"d_km": 0.0, "ele": None}]
        else:
            profile = _online_profile(coords)

    total_km = _coords_total_km(coords)
    d = [p["d_km"] for p in profile]
    ele = [p["ele"] for p in profile]
    # ~500m 箱型平滑（窗口点数 = 500m / 间距）→ 压 DEM 噪声、定爬坡边界
    step_km = _median_step_km(d) or 0.1
    ele_s = box_smooth(ele, _odd(round(0.5 / step_km)))
    profile = [
        {"d_km": d[i], "ele": (round(ele_s[i], 1) if ele_s[i] is not None else None)}
        for i in range(len(d))
    ]

    ascent = 0.0
    max_slope = 0.0
    last: float | None = None
    for i in range(len(d)):
        e = ele_s[i]
        if e is None:
            last = None
            continue
        if last is not None:
            dd = d[i] - d[i - 1]
            if dd > 0:
                diff = e - last
                ascent += max(0.0, diff)
                max_slope = max(max_slope, abs(diff) / (dd * 10.0))  # %(每100m 1%)
        last = e
    has = any(e is not None for e in ele_s)
    climbs: list[dict[str, Any]] = []
    if has and all(e is not None for e in ele_s):
        # 单元内"最大坡度"用更细的 ~300m 平滑复核（避免整段 500m 平滑抹平短陡坡）
        ele_fine = box_smooth(ele, _odd(round(0.3 / step_km)))
        climbs = detect_climbs(d, ele_s, ele_fine)

    total_km = round(total_km, 1)
    ascent_res = round(ascent, 0) if has else None
    slope_res = round(ascent / (total_km * 10.0), 1) if has and total_km > 0 else None
    max_res = round(max_slope, 1) if has else None
    score = total_km * 0.4 + ((ascent_res or 0.0) * 0.01)
    level = "轻松" if score < 5 else ("中等" if score < 10 else ("较难" if score < 16 else "困难"))
    return {
        "profile": profile,
        "climbs": climbs,
        "total_km": total_km,
        "ascent_m": ascent_res,
        "avg_slope_pct": slope_res,
        "max_slope_pct": max_res,
        "difficulty": level,
    }


def elevation_profile(archive: "Archive", routebook_id: int) -> dict[str, Any]:
    """整条路线海拔剖面 + 爬坡单元（海拔曲线源）。按路书已存几何取坐标。

    顺序：① 库内快照（保存时已算、与几何同步）→ 直接返回；② 本地 DEM 缓存；③ 在线点高程兜底。
    ②/③ 算出有效高程后**回写 stats_json（写穿）**——下次（列表/详情/本端点）零请求秒出。
    """
    book = archive.get_routebook(routebook_id)
    if book is None:
        raise ValueError(f"路书不存在: {routebook_id}")
    snap = ((book.get("stats") or {}).get("elevation")) or None
    if snap and _profile_coverage(snap.get("profile", [])) >= _PROFILE_COVERAGE_MIN:
        return snap
    geo = (book.get("geometry") or {}).get("geojson")
    coords = (geo or {}).get("coordinates") or []
    prof = _elevation_profile_from_coords(coords, dem.cache_dir(archive.root))
    if _profile_coverage(prof["profile"]) >= _PROFILE_COVERAGE_MIN:
        archive.set_routebook_elevation(routebook_id, prof)  # 写穿：下次走 ① 秒出
    return prof


def segments_metrics(archive: "Archive", routebook_id: int) -> dict[str, Any]:  # noqa: C901 - 呈现层聚合
    """把路线按相邻途经点切成"赛段"，每段给距离/类别/坡度/难度（环法式信息）。

    - distance_m：引擎路网真值；手绘段/直线段用段自身长度。
    - ascent_m：仅当途经点带 ele 才可算（当前 pack/point 未内置海拔 → None，
      前端显示"—"，等后端注入 DEM/途经点 ele 后自动启用）。
    - avg_slope_pct：ascent/距离。
    - difficulty：基于 距离 + 骑行路面友好度 的经验打分（0~5：轻松~困难）。

    Returns: {"segments":[...],"totals":{distance_km, ascent_m|None, difficulty_max}}
    """
    book = archive.get_routebook(routebook_id)
    if book is None:
        raise ValueError(f"路书不存在: {routebook_id}")
    points = [p for p in book["points"] if p.get("lat") is not None and p.get("lng") is not None]
    if len(points) < 2:
        raise ValueError("有坐标点不足 2 个，无法计算赛段")
    manual = book.get("manual_segments") or {}
    mode = book["mode"]; profile = _ALT_PROFILES[0]
    graph = archive._graph_for_points(points, mode)  # 跨区域则用/建走廊包；取不到回退当前包

    segments: list[dict[str, Any]] = []
    total_km = 0.0
    total_ascent: float | None = None
    diff_score = 0.0
    for i in range(len(points) - 1):
        a, b = points[i], points[i + 1]
        key = _seg_key(a, b)
        seg_m: float
        if graph is not None and key not in manual:
            try:
                _, seg_m = _route_pair(graph, a["lat"], a["lng"], b["lat"], b["lng"], mode, profile, None)
            except Exception:
                seg_m = haversine_km(a["lat"], a["lng"], b["lat"], b["lng"]) * 1000.0
        elif key in manual:
            c = manual[key]["line"]["coordinates"]
            if len(c) >= 2:
                seg_m = _line_km(c) * 1000.0
            else:
                seg_m = haversine_km(a["lat"], a["lng"], b["lat"], b["lng"]) * 1000.0
        else:
            seg_m = haversine_km(a["lat"], a["lng"], b["lat"], b["lng"]) * 1000.0
        km = seg_m / 1000.0
        total_km += km
        # 爬升（仅当有 ele）
        ascent_seg: float | None = None
        if a.get("ele") is not None and b.get("ele") is not None:
            ascent_seg = max(0.0, b["ele"] - a["ele"])
            total_ascent = (total_ascent or 0.0) + ascent_seg
        slope = None
        if ascent_seg is not None and km > 0:
            slope = round(ascent_seg / km, 1)
        seg_score = km * 0.4 + (ascent_seg or 0.0) * 0.01
        diff_score = max(diff_score, seg_score)
        segments.append({
            "from": a.get("name") or f"#{a['id']}",
            "to": b.get("name") or f"#{b['id']}",
            "segkey": key,
            "distance_km": round(km, 1),
            "ascent_m": round(ascent_seg, 0) if ascent_seg is not None else None,
            "avg_slope_pct": slope,
            "difficulty": min(5, int(round(seg_score))),
            "hand": key in manual,
        })
    # 难度分级文本
    level = "轻松" if diff_score < 5 else ("中等" if diff_score < 10 else ("较难" if diff_score < 16 else "困难"))
    return {
        "segments": segments,
        "totals": {
            "distance_km": round(total_km, 1),
            "ascent_m": round(total_ascent, 0) if total_ascent is not None else None,
            "difficulty": level,
        },
    }


def _route_pair(
    graph: RoutingGraph,
    lat1: float, lng1: float, lat2: float, lng2: float,
    mode: str, profile: str, pois: list[tuple[float, float]] | None,
    avoid_edges: set[tuple[int, int]] | None = None,
    want_edges: bool = False,
) -> tuple[list[list[float]], float] | tuple[list[list[float]], float, set[tuple[int, int]]]:
    """两点间走路网真路径（可达）；不可达/两端 snap 同节点 → 直线（自证可达）。

    - ``avoid_edges``：上一轮已用有向边集，命中则加权（备选路线用），默认 None。
    - ``want_edges=False``（默认）Return: ([lng,lat], distance_m)，ABI 不变。
    - ``want_edges=True`` Return: ([lng,lat], distance_m, used_edges)——used_edges 为该段
      实走路网边的**双向标记**集合（供 keep 下一轮 avoid）；退直线时为 空集。
    """
    fa = _nearest_node(graph, lat1, lng1, mode)
    fb = _nearest_node(graph, lat2, lng2, mode)
    path = _a_star(graph, fa, fb, mode, profile, pois, avoid_edges)
    if path and len(path) >= 2:
        seg_c = [[graph.nodes[n][1], graph.nodes[n][0]] for n in path]
        seg_m = 0.0
        for j in range(len(path) - 1):
            e = _edges_between(graph, path[j], path[j + 1])
            if e is not None:
                seg_m += e.distance_m
        if want_edges:
            return seg_c, seg_m, _path_edges(graph, path)
        return seg_c, seg_m
    straight = [[lng1, lat1], [lng2, lat2]]
    fallback_m = haversine_km(lat1, lng1, lat2, lng2) * 1000.0
    if want_edges:
        return straight, fallback_m, set()
    return straight, fallback_m


def _route_seq(
    graph: RoutingGraph,
    seq_latlon: list[tuple[float, float]],
    mode: str, profile: str, pois: list[tuple[float, float]] | None,
    avoid_edges: set[tuple[int, int]] | None = None,
) -> tuple[list[list[float]], float]:
    """沿 (lat,lng) 序列逐子段走路网；eq 不可达子段直线。拼接返回 [lng,lat] + 总米。"""
    out: list[list[float]] = []
    total_m = 0.0
    for i in range(len(seq_latlon) - 1):
        lat1, lng1 = seq_latlon[i]
        lat2, lng2 = seq_latlon[i + 1]
        sub, sub_m = _route_pair(graph, lat1, lng1, lat2, lng2, mode, profile, pois, avoid_edges)
        total_m += sub_m
        if out and out[-1] == sub[0]:
            out.extend(sub[1:])
        else:
            out.extend(sub)
    return out, total_m


def _compute_segments(
    graph: RoutingGraph,
    located: list[dict[str, Any]],
    manual: dict[str, dict[str, Any]],
    mode: str,
    profile: str,
    pois: list[tuple[float, float]] | None,
    avoid_edges: set[tuple[int, int]] | None = None,
    want_edges: bool = False,
) -> tuple[list[list[float]], float, set[tuple[int, int]] | None]:
    """按 located 相邻点对逐段拼线（重算与备选路由共用）。

    语义与 recalc 完全一致：
    - 该点对有手绘段 → 用手绘线（引擎不过问）；**不传 avoid、want_edges 时也不回收边**
      （用户固化段在各候选间恒定，不污染 avoid 集）。
    - 否则引擎算路（可带 avoid 惩罚）；引擎不可达 → 保留两点直线（used 记空集）。
    - 拼接去重公共端点；有坐标点不足 2 个 → ValueError。
    Returns: (coords, total_m, used_edges|None)；want_edges=True 才收集 used_edges。
    """
    coords: list[list[float]] = []
    total_m = 0.0
    used: set[tuple[int, int]] = set()
    for i in range(0, len(located) - 1):
        a, b = located[i], located[i + 1]
        seg = manual.get(_seg_key(a, b))
        if seg:
            line = seg.get("line") or {}
            seg_coords = line.get("coordinates") or []
            if len(seg_coords) >= 2:
                seq_latlon = [(c[1], c[0]) for c in seg_coords]  # [lng,lat] → (lat,lng)
                seg_c, seg_m = _route_seq(graph, seq_latlon, mode, profile, pois or None)
            else:
                seg_c, seg_m = _route_pair(
                    graph, a["lat"], a["lng"], b["lat"], b["lng"], mode, profile, pois or None
                )
        else:
            if want_edges:
                seg_c, seg_m, seg_used = _route_pair(
                    graph, a["lat"], a["lng"], b["lat"], b["lng"],
                    mode, profile, pois or None, avoid_edges, want_edges=True,
                )
                used.update(seg_used)
            else:
                seg_c, seg_m = _route_pair(
                    graph, a["lat"], a["lng"], b["lat"], b["lng"], mode, profile, pois or None, avoid_edges
                )
        total_m += seg_m
        if coords and coords[-1] == seg_c[0]:
            coords.extend(seg_c[1:])
        else:
            coords.extend(seg_c)
    if len(coords) < 2:
        raise ValueError("有坐标点不足 2 个，无法生成路线，请补充途经点")
    return coords, total_m, (used if want_edges else None)


def _coords_key(coords: list[list[float]]) -> tuple[tuple[float, float], ...]:
    """候选去重键：坐标 4 位小数（~11m），吃掉两端几十米的近重复。"""
    return tuple((round(c[0], 4), round(c[1], 4)) for c in coords)


# 备选里程护栏倍率：真实里程 > 基线×该值 → 判定为"为绕而绕"的畸形长线，丢弃并终止。
# 取 4.0 而非更紧：合法的河流绿道/绕行礼让往往比主干道直行多 3 倍以上（fixture 里 9km vs 2.5km）。
_MAX_ALT_DIST_RATIO = 4.0


def _compute_candidates(
    graph: RoutingGraph,
    located: list[dict[str, Any]],
    manual: dict[str, dict[str, Any]],
    mode: str,
    profile: str,
    pois: list[tuple[float, float]] | None,
    count: int,
) -> list[dict[str, Any]]:
    """按「性格 profile」各算一条候选（纯函数，不落库；备选与草稿共用）。

    - 每条性格 = 一套转角/切换权重（routing._ALT_PROFILES，可扩展）；候选之间**允许共用
      路段**——不做"已用边惩罚"，只在性格不同处自然分叉（更贴近真实多方案，也避免惩罚
      压塌启发式导致 A* 爆炸）。第一条为首选性格（省时顺直）。
    - 里程护栏：真实里程 > 首选×_MAX_ALT_DIST_RATIO 的畸形长线丢弃。
    - 去重：同坐标线只留一条。
    - 手绘段（manual 传参）各候选恒定。
    """
    from .routing import _ALT_PROFILES

    limit = max(1, min(int(count or 3), 5))
    profiles = list(_ALT_PROFILES) or [profile]  # 空注册表兜底用传入性格
    candidates: list[dict[str, Any]] = []
    seen: set[Any] = set()
    baseline_km: float | None = None
    for prof in profiles:
        if len(candidates) >= limit:
            break
        try:
            coords, total_m, _ = _compute_segments(graph, located, manual, mode, prof, pois or None)
        except AStarBudgetExceeded:
            continue  # 该性格超预算：跳过（不画直线误导），保留其它性格的候选
        distance_km = round(total_m / 1000.0, 1)
        if baseline_km is None:
            baseline_km = distance_km
        elif distance_km > baseline_km * _MAX_ALT_DIST_RATIO:
            continue  # 畸形长线（为绕而绕）丢弃
        ck = _coords_key(coords)
        if ck in seen:
            continue
        seen.add(ck)
        candidates.append(
            {
                "line": {"type": "LineString", "coordinates": coords},
                "distance_km": distance_km,
                "time_min": route_time_min(graph, coords, mode),
            }
        )
    return candidates


def _parse_manual_segments(raw: str | None) -> dict[str, dict[str, Any]]:
    """解析 manual_segments JSON（损坏/空 → {}）。"""
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for key, seg in data.items():
        if isinstance(seg, dict) and seg.get("line"):
            out[str(key)] = seg
    return out


def _line_km(coords: list[list[float]]) -> float:
    """GeoJSON 线（[lng,lat]）球面长 km。"""
    m = 0.0
    for i in range(len(coords) - 1):
        lng1, lat1 = coords[i]
        lng2, lat2 = coords[i + 1]
        m += haversine_km(lat1, lng1, lat2, lng2)
    return m


def _parse_geojson(raw: str | None) -> Any | None:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def _parse_stats(raw: str | None) -> dict[str, Any] | None:
    """解析 stats_json 计算快照（空/损坏/非 dict → None；不抛错，展示层按无快照处理）。"""
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _parse_loop_center(raw: str | None) -> dict[str, Any] | None:
    """解析 loop_center JSON（空/损坏/非 dict/缺坐标 → None）。"""
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    lat, lng = data.get("lat"), data.get("lng")
    if lat is None or lng is None:
        return None
    return {"name": data.get("name") or "", "lat": lat, "lng": lng}


def _routebook_header(b: RouteBook) -> dict[str, Any]:
    return {
        "id": b.id,
        "name": b.name,
        "mode": b.mode,
        "mileage_km": b.mileage_km,
        "mileage_manual": b.mileage_manual,
        "duration_min": b.duration_min,
        "geometry": {"source": b.geometry_source, "geojson": _parse_geojson(b.geometry_json)},
        "manual_segments": _parse_manual_segments(b.manual_segments),
        "loop": bool(b.loop),
        "loop_center": _parse_loop_center(b.loop_center),
        # 计算快照（elevation 剖面/坡度/难度 + 骑行星级；几何变化时后端重算，列表零重算展示）
        "stats": _parse_stats(b.stats_json),
        "created_epoch": b.created_epoch,
        "updated_epoch": b.updated_epoch,
    }


def _routebook_dict(
    book: RouteBook, points: list[dict[str, Any]], stops: list[dict[str, Any]]
) -> dict[str, Any]:
    return {**_routebook_header(book), "points": points, "stops": stops}


def _point_dict(p: RoutePoint) -> dict[str, Any]:
    return {
        "id": p.id,
        "seq": p.seq,
        "name": p.name,
        "lat": p.lat,
        "lng": p.lng,
        "pos_kind": p.pos_kind,
        "stop_type": p.stop_type,
        "stop_name": p.stop_name,
        "stop_note": p.stop_note,
    }


def _stop_dict(st: RouteStop) -> dict[str, Any]:
    return {
        "id": st.id,
        "name": st.name,
        "lat": st.lat,
        "lng": st.lng,
        "pos_kind": st.pos_kind,
        "stop_type": st.stop_type,
        "stop_note": st.stop_note,
    }


def _city_dict(c: City, visit_count: int = 0, place_count: int = 0) -> dict[str, Any]:
    return {
        "id": c.id,
        "name": c.name,
        "lat": c.lat,
        "lng": c.lng,
        "note": c.note,
        "lit": visit_count > 0,
        "visit_count": visit_count,
        "place_count": place_count,
    }


def _place_dict(p: Place, visit_count: int = 0) -> dict[str, Any]:
    return {
        "id": p.id,
        "city_id": p.city_id,
        "kind": p.kind,
        "name": p.name,
        "lat": p.lat,
        "lng": p.lng,
        "note": p.note,
        "lit": visit_count > 0,
        "visit_count": visit_count,
    }


def _visit_dict(v: Visit) -> dict[str, Any]:
    return {
        "id": v.id,
        "place_id": v.place_id,
        "trip_id": v.trip_id,
        "at": {"local": v.at_local, "tz": v.at_tz, "epoch": v.at_epoch},
        "rating": v.rating,
        "review": v.review,
        "place_name_snapshot": v.place_name_snapshot,
        "tags": _parse_tags(v.tags),
        "label": v.label,
        "companions": _parse_list(v.companions),
        "pos_kind": v.pos_kind,
        "gpx_path": v.gpx_path,
        "drawn_geojson": v.drawn_geojson,
        "difficulty": v.difficulty,
        "created_epoch": v.created_epoch,
    }


def _media_dict(m: Media, stored: StoredFile) -> dict[str, Any]:
    return {
        "id": m.id,
        "kind": m.kind,
        "status": m.status,
        "visit_id": m.visit_id,
        "trip_id": m.trip_id,
        "city_id": m.city_id,
        "taken_at": {"local": m.taken_at_local, "tz": m.taken_at_tz, "epoch": m.taken_at_epoch},
        "gps": {"lat": m.gps_lat, "lng": m.gps_lng, "accuracy": m.gps_accuracy},
        "size_bytes": stored.size_bytes,
        "file": f"/api/media/{m.id}/file",
        "thumb": f"/api/media/{m.id}/thumb",
    }


def _leg_dict(leg: TransportLeg) -> dict[str, Any]:
    return {
        "id": leg.id,
        "trip_id": leg.trip_id,
        "from": leg.from_text,
        "to": leg.to_text,
        "mode": leg.mode,
        "depart": {"local": leg.depart_local, "epoch": leg.depart_epoch},
        "arrive": {"local": leg.arrive_local, "epoch": leg.arrive_epoch},
        "note": leg.note,
        "sort_order": leg.sort_order,
        "price": leg.price,
    }
