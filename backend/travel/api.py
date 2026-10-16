"""HTTP API 路由。"""

from __future__ import annotations

import threading
import uuid
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse
from starlette.concurrency import run_in_threadpool

from . import dem as dem
from . import pbfstore as pbfstore
from . import tilebuild as tilebuild
from . import tileserver as tileserver
from .city_coords import lookup as city_lookup
from .config import DEFAULT_TIMEZONE
from .geocode import geocode as geocode_online
from .parser import parse_text
from .region_acquirers import (
    RegionUnavailable,
    _http_download,
    acquire_region,
    build_spec,
    resolve_extract,
)
from .schemas import (
    CityIn,
    DemPrefetchIn,
    LegIn,
    LegPatch,
    MediaBatchIn,
    ParseIn,
    PbfDeleteIn,
    PbfDownloadIn,
    PbfResolveIn,
    PbfUpdateIn,
    PlaceIn,
    PlacePatch,
    RegionEnsureIn,
    RouteBookIn,
    RouteBookPatch,
    RouteLoopIn,
    RoutePlanIn,
    RouteProfileIn,
    RouteWarmIn,
    TileEnsureIn,
    TilePlanIn,
    TripIn,
    TripPatch,
    VisitIn,
    VisitPatch,
)
from .store import Archive

router = APIRouter()


def _archive(request: Request) -> Archive:
    return request.app.state.archive


def _bad(exc: ValueError) -> HTTPException:
    return HTTPException(status_code=400, detail=str(exc))


@router.get("/health")
def health() -> dict[str, object]:
    return {"ok": True}


@router.post("/import/parse")
def parse_note(payload: ParseIn) -> dict[str, object]:
    """便签文本 → 骨架草案（只切不认，先展示后入库；不落库）。"""
    return parse_text(payload.text, tz=payload.tz)


@router.get("/dashboard")
def dashboard(request: Request) -> dict[str, object]:
    return _archive(request).dashboard()


@router.get("/trips")
def list_trips(request: Request) -> list[dict[str, object]]:
    return _archive(request).list_trips()


@router.post("/trips", status_code=201)
def create_trip(payload: TripIn, request: Request) -> dict[str, object]:
    try:
        return _archive(request).create_trip(
            payload.name,
            note=payload.note,
            start_local=payload.start_local,
            end_local=payload.end_local,
            tz=payload.tz,
            tags=payload.tags,
        )
    except ValueError as exc:
        raise _bad(exc) from exc


@router.get("/trips/{trip_id}")
def get_trip(trip_id: int, request: Request) -> dict[str, object]:
    trip = _archive(request).get_trip(trip_id)
    if trip is None:
        raise HTTPException(status_code=404, detail="行程不存在")
    return trip


@router.patch("/trips/{trip_id}")
def update_trip(trip_id: int, payload: TripPatch, request: Request) -> dict[str, object]:
    fields = {k: v for k, v in payload.model_dump().items() if v is not None}
    try:
        return _archive(request).update_trip(trip_id, fields)
    except ValueError as exc:
        raise _bad(exc) from exc


@router.delete("/trips/{trip_id}", status_code=204)
def delete_trip(trip_id: int, request: Request) -> None:
    try:
        _archive(request).delete_trip(trip_id)
    except ValueError as exc:
        raise _bad(exc) from exc


@router.get("/cities")
def list_cities(request: Request, lit: bool = False) -> list[dict[str, object]]:
    return _archive(request).list_cities(lit_only=lit)


@router.post("/cities", status_code=201)
def create_city(payload: CityIn, request: Request) -> dict[str, object]:
    try:
        return _archive(request).create_city(payload.name, lat=payload.lat, lng=payload.lng, note=payload.note)
    except ValueError as exc:
        raise _bad(exc) from exc


@router.get("/cities/{city_id}")
def get_city(city_id: int, request: Request) -> dict[str, object]:
    city = _archive(request).get_city(city_id)
    if city is None:
        raise HTTPException(status_code=404, detail="城市不存在")
    return city


@router.get("/places")
def list_places(
    request: Request,
    city_id: int | None = None,
    kind: str | None = None,
    lit: bool = False,
) -> list[dict[str, object]]:
    return _archive(request).list_places(city_id=city_id, kind=kind, lit_only=lit)


@router.get("/geoip")
async def geoip(request: Request) -> dict[str, object] | None:
    """按出口 IP 定位城市（匿名无 key，DESIGN §9 边界内）。失败/超时返回 None。

    Returns: {city, region, country, lat, lng, ip} | None
    """
    from .geocode import ip_geo

    return await ip_geo()


@router.get("/nearest-road")
def nearest_road(request: Request, lat: float, lng: float, mode: str = "driving") -> dict[str, object] | None:
    """点击坐标 → 最近的路网边（这条道路）。返回 {u,v,category,distance} | 无路网 → 400。"""
    from .routing import nearest_edge

    archive = _archive(request)
    # 按点击点取图（当前图覆盖即用；否则按该点小走廊建）——无图/建不出 → 回退当前图。
    graph = archive._graph_for_points([{"lat": lat, "lng": lng}], mode) or archive._routing_graph
    if graph is None:
        raise HTTPException(status_code=400, detail="无可用路网图（本地无覆盖该区域的 PBF）")
    hit = nearest_edge(graph, lat, lng, mode)
    if hit is None:
        raise HTTPException(status_code=400, detail="该模式下无可走道路（可能断网/无路网数据）")
    return hit


@router.get("/reversegeocode")
async def reversegeocode(request: Request, lat: float, lng: float) -> dict[str, object] | None:
    """逆地理编码：坐标 → 附近地名/邮政地址（匿名，DESIGN §9 边界内）。失败返回 None。

    Returns: {name, display, address} | None
    """
    from .geocode import reverse_geocode

    return await reverse_geocode(lat, lng)


@router.get("/geocode")
async def geocode(
    request: Request, q: str, city_id: int | None = None, city_hint: str | None = None
) -> list[dict[str, object]]:
    """匿名在线地理编码：Nominatim + Photon 并行查地名 → 坐标（DESIGN §9 边界内，无账号外发）。

    q: 用户输入的地名（可含城市前缀消歧，如"都江堰南桥"）。
    city_id: 当前路书所选本地城市 id（非强制约束；与 city_hint 二选一，name 优先用）。
    city_hint: 城市名提示（如"都江堰"——即使该城市不在本地 cities 表，也要限定搜索范围，
               避免无城市限定把独特/同名地名错匹配到全国别处）。
    Returns: [{name, display, lat, lng, source, sources[]}] —— 失败/超时返回 []
    """
    hint = city_hint
    if hint is None and city_id is not None:
        try:
            c = _archive(request).get_city(city_id)
            if c and c.get("name"):
                hint = c["name"]
        except Exception:
            # 取城市名仅作提示，失败不阻塞地理编码
            hint = None
    return await geocode_online(q, hint)


@router.post("/places", status_code=201)
def create_place(payload: PlaceIn, request: Request) -> dict[str, object]:
    try:
        return _archive(request).create_place(
            payload.name,
            kind=payload.kind,
            city_id=payload.city_id,
            lat=payload.lat,
            lng=payload.lng,
            note=payload.note,
        )
    except ValueError as exc:
        raise _bad(exc) from exc


@router.patch("/places/{place_id}")
def update_place(place_id: int, payload: PlacePatch, request: Request) -> dict[str, object]:
    fields = {k: v for k, v in payload.model_dump().items() if v is not None}
    try:
        return _archive(request).update_place(place_id, fields)
    except ValueError as exc:
        raise _bad(exc) from exc


@router.delete("/places/{place_id}", status_code=204)
def delete_place(place_id: int, request: Request) -> None:
    try:
        _archive(request).delete_place(place_id)
    except ValueError as exc:
        raise _bad(exc) from exc


@router.get("/places/{place_id}/visits")
def list_place_visits(place_id: int, request: Request) -> list[dict[str, object]]:
    return _archive(request).list_visits(place_id=place_id)


@router.post("/places/{place_id}/visits", status_code=201)
def create_visit(place_id: int, payload: VisitIn, request: Request) -> dict[str, object]:
    try:
        return _archive(request).create_visit(
            place_id,
            trip_id=payload.trip_id,
            at_local=payload.at_local,
            tz=payload.tz,
            rating=payload.rating,
            review=payload.review,
            tags=payload.tags,
            label=payload.label,
            companions=payload.companions,
            pos_kind=payload.pos_kind,
            gpx_path=payload.gpx_path,
            drawn_geojson=payload.drawn_geojson,
            difficulty=payload.difficulty,
        )
    except ValueError as exc:
        raise _bad(exc) from exc


@router.get("/visits")
def list_visits(request: Request, trip_id: int | None = None) -> list[dict[str, object]]:
    return _archive(request).list_visits(trip_id=trip_id)


@router.delete("/visits/{visit_id}", status_code=204)
def delete_visit(visit_id: int, request: Request) -> None:
    try:
        _archive(request).delete_visit(visit_id)
    except ValueError as exc:
        raise _bad(exc) from exc


@router.patch("/visits/{visit_id}")
def update_visit(visit_id: int, payload: VisitPatch, request: Request) -> dict[str, object]:
    fields = {k: v for k, v in payload.model_dump().items() if v is not None}
    try:
        return _archive(request).update_visit(visit_id, fields)
    except ValueError as exc:
        raise _bad(exc) from exc


@router.post("/media", status_code=201)
async def upload_media(
    request: Request,
    file: UploadFile = File(...),
    visit_id: int | None = Form(None),
    trip_id: int | None = Form(None),
    city_id: int | None = Form(None),
    taken_at_local: str | None = Form(None),
    tz: str = Form(DEFAULT_TIMEZONE),
    gps_lat: float | None = Form(None),
    gps_lng: float | None = Form(None),
    gps_accuracy: float | None = Form(None),
) -> dict[str, object]:
    archive = _archive(request)
    tmp = archive.root / "tmp" / f"upload_{file.filename or 'media'}"
    tmp.parent.mkdir(parents=True, exist_ok=True)
    with tmp.open("wb") as out:
        while chunk := await file.read(1024 * 1024):
            out.write(chunk)
    await file.close()
    try:
        return archive.ingest_media_path(
            tmp,
            file.filename or "media.bin",
            visit_id=visit_id,
            trip_id=trip_id,
            city_id=city_id,
            taken_at_local=taken_at_local,
            tz=tz,
            gps_lat=gps_lat,
            gps_lng=gps_lng,
            gps_accuracy=gps_accuracy,
        )
    except ValueError as exc:
        raise _bad(exc) from exc
    finally:
        tmp.unlink(missing_ok=True)


@router.get("/media")
def list_media(
    request: Request,
    visit_id: int | None = None,
    trip_id: int | None = None,
    status: str | None = None,
) -> list[dict[str, object]]:
    return _archive(request).list_media(visit_id=visit_id, trip_id=trip_id, status=status)


@router.get("/media/{media_id}/file")
def media_file(media_id: int, request: Request) -> FileResponse:
    path = _archive(request).media_abs_path(media_id)
    return FileResponse(path)


@router.get("/media/{media_id}/thumb")
def media_thumb(media_id: int, request: Request) -> FileResponse:
    rel = _archive(request).ensure_thumb(media_id)
    if rel is None:
        raise HTTPException(status_code=404, detail="缩略图不可用")
    return FileResponse(_archive(request).abs_path(rel), media_type="image/jpeg")


@router.delete("/media/{media_id}", status_code=204)
def delete_media(media_id: int, request: Request) -> None:
    try:
        _archive(request).delete_media(media_id)
    except ValueError as exc:
        raise _bad(exc) from exc


@router.patch("/media/batch")
def batch_media(payload: MediaBatchIn, request: Request) -> dict[str, int]:
    try:
        return _archive(request).batch_media(payload.ids, payload.action)
    except ValueError as exc:
        raise _bad(exc) from exc


@router.get("/routebooks")
def list_routebooks(request: Request) -> list[dict[str, object]]:
    return _archive(request).list_routebooks()


@router.post("/routebooks", status_code=201)
def create_routebook(payload: RouteBookIn, request: Request) -> dict[str, object]:
    try:
        return _archive(request).create_routebook(
            payload.name,
            mode=payload.mode,
            points=[p.model_dump() for p in payload.points],
            stops=[s.model_dump() for s in payload.stops],
            loop=payload.loop,
            loop_center=payload.loop_center,
        )
    except ValueError as exc:
        raise _bad(exc) from exc


@router.get("/routebooks/{routebook_id}")
def get_routebook(routebook_id: int, request: Request) -> dict[str, object]:
    book = _archive(request).get_routebook(routebook_id)
    if book is None:
        raise HTTPException(status_code=404, detail="路书不存在")
    return book


@router.patch("/routebooks/{routebook_id}")
def update_routebook(routebook_id: int, payload: RouteBookPatch, request: Request) -> dict[str, object]:
    # model_dump() 已把嵌套 RoutePointIn/RouteStopIn 序列化为 dict，直接透传
    fields = {k: v for k, v in payload.model_dump().items() if v is not None}
    try:
        return _archive(request).update_routebook(routebook_id, fields)
    except ValueError as exc:
        raise _bad(exc) from exc


@router.get("/routebooks/{routebook_id}/elevation-profile")
def route_elevation_profile(routebook_id: int, request: Request) -> dict[str, object]:
    """整条路线海拔剖面 + 爬坡单元（海拔曲线/爬坡单元列表源）。本地 DEM 优先，无则在线。"""
    try:
        from .store import elevation_profile as _elev_profile

        return _elev_profile(_archive(request), routebook_id)
    except ValueError as exc:
        raise _bad(exc) from exc


@router.get("/routebooks/{routebook_id}/segments-metrics")
def route_segments_metrics(routebook_id: int, request: Request) -> dict[str, object]:
    """赛段指标（环法式）：按相邻途经点切段，返回各段距离/爬升/坡度/难度 + 汇总。"""
    try:
        from .store import segments_metrics as _seg_metrics

        return _seg_metrics(_archive(request), routebook_id)
    except ValueError as exc:
        raise _bad(exc) from exc


@router.get("/routebooks/{routebook_id}/quality")
def route_routebook_quality(routebook_id: int, request: Request) -> dict[str, object]:
    """骑行路线质量评分（1–5 星 + 四维分项）。需路网包。"""
    try:
        return _archive(request).routebook_quality(routebook_id)
    except ValueError as exc:
        raise _bad(exc) from exc


@router.post("/routebooks/{routebook_id}/recalc")
def recalc_routebook(
    routebook_id: int,
    request: Request,
    mode: str | None = None,
) -> dict[str, object]:
    """途经点/模式变更 → 重算引擎线（S3）。

    mode 可选：传入则覆盖本次算路模式（不传则用 book 当前值）。前端改模式已即时
    PATCH 落库，这里收下作双保险——避免用户改模式后没保存就重算回退默认。
    """
    try:
        return _archive(request).recalc_routebook(routebook_id, mode=mode)
    except ValueError as exc:
        raise _bad(exc) from exc


@router.post("/routebooks/{routebook_id}/alternatives")
def routebook_alternatives(
    routebook_id: int,
    request: Request,
    mode: str | None = None,
    count: int = Query(default=3, ge=1, le=5),
) -> dict[str, object]:
    """生成 N 条备选路线（按性格各算一条，允许共用路段，仅预览不落库）。

    返回 {"candidates": [{"line": …LineString, "distance_km": …, "time_min": …}]}。
    override 书 / 无路网图 / 坐标点不足 → 400。
    """
    try:
        candidates = _archive(request).alternate_routes(
            routebook_id, mode=mode, count=count
        )
    except ValueError as exc:
        raise _bad(exc) from exc
    return {"candidates": candidates}


@router.post("/planner/plan")
def plan_draft(payload: RoutePlanIn, request: Request) -> dict[str, object]:
    """无状态规划（草稿/已存在共用）：按请求的途经点/停靠/手绘段算一条引擎线，**不落库**。

    返回 {"line": LineString, "distance_km"}。无路网图 / 坐标点不足 → 400。
    """
    try:
        archive = _archive(request)
        return archive.plan_draft(
            [p.model_dump() for p in payload.points],
            [s.model_dump() for s in payload.stops],
            payload.manual_segments,
            mode=payload.mode,
        )
    except ValueError as exc:
        raise _bad(exc) from exc


@router.post("/planner/alternatives")
def plan_draft_alternatives(
    payload: RoutePlanIn,
    request: Request,
    count: int = Query(default=3, ge=1, le=5),
) -> dict[str, object]:
    """无状态备选（草稿/已存在共用，不落库）。返回 {"candidates": [{line, distance_km, time_min}]}。"""
    try:
        archive = _archive(request)
        candidates = archive.plan_draft_alternatives(
            [p.model_dump() for p in payload.points],
            [s.model_dump() for s in payload.stops],
            payload.manual_segments,
            mode=payload.mode,
            count=count,
        )
    except ValueError as exc:
        raise _bad(exc) from exc
    return {"candidates": candidates}


@router.post("/planner/profile")
def plan_draft_profile(payload: RouteProfileIn, request: Request) -> dict[str, object]:
    """无状态海拔剖面 + 爬坡单元（草稿/已存在共用，不落库）：按 line 坐标采样（本地 DEM 优先）。

    返回形状与 /routebooks/{id}/elevation-profile 一致。坐标不足 → 400。
    """
    try:
        return _archive(request).profile_from_line(payload.line)
    except ValueError as exc:
        raise _bad(exc) from exc


_WARM_INFLIGHT: dict[str, str] = {}
_WARM_LOCK = threading.Lock()


def _warm_key(payload: "RouteWarmIn") -> str:
    """按本次规划的点集合 bbox 做去重键（同走廊并发只建一次）。"""
    pts: list[tuple[float, float]] = []
    for src in (payload.anchor, payload.center, *(payload.waypoints or []), *(payload.points or [])):
        if src is not None and src.lat is not None and src.lng is not None:
            pts.append((src.lat, src.lng))
    if not pts:
        return "empty"
    lats = [p[0] for p in pts]
    lngs = [p[1] for p in pts]
    return f"{payload.mode}|{min(lats):.4f},{min(lngs):.4f},{max(lats):.4f},{max(lngs):.4f}"


def _warm_points(payload: "RouteWarmIn") -> list[dict[str, Any]]:
    """预热要用的点序列：环线=锚点+途经点；否则=points。"""
    if payload.anchor is not None and payload.anchor.lat is not None:
        return [payload.anchor.model_dump()] + [w.model_dump() for w in (payload.waypoints or [])]
    return [p.model_dump() for p in (payload.points or [])]


def _warm_loop(payload: "RouteWarmIn") -> dict[str, Any] | None:
    """环线预热参数（无锚点 → None）。"""
    if payload.anchor is None or payload.anchor.lat is None or payload.anchor.lng is None:
        return None
    from .store import _loop_radius_km

    chain = _warm_points(payload)
    ap = (payload.anchor.lat, payload.anchor.lng)
    cp = (
        (payload.center.lat, payload.center.lng)
        if payload.center is not None and payload.center.lat is not None and payload.center.lng is not None
        else None
    )
    located = [(p["lat"], p["lng"]) for p in chain if p.get("lat") is not None]
    return {
        "anchor": ap, "center": cp, "mode": payload.mode,
        "radius_km": _loop_radius_km(ap, located + ([cp] if cp else []), payload.max_perimeter_km),
        "min_perimeter_km": 10.0, "max_perimeter_km": payload.max_perimeter_km, "max_candidates": 4,
    }


def _warm_worker(job_id: str, key: str, archive: Any, payload: "RouteWarmIn") -> None:
    def progress(msg: str, frac: float) -> None:
        with _REGION_JOBS_LOCK:
            job = _REGION_JOBS.get(job_id)
            if job is not None:
                job["message"], job["progress"] = msg, frac

    try:
        progress("按需建走廊图…", 0.2)
        points = _warm_points(payload)
        loop = _warm_loop(payload)
        ok = archive.warm_graph(points, payload.mode, loop=loop)
        with _REGION_JOBS_LOCK:
            job = _REGION_JOBS.get(job_id)
            if job is not None:
                job.update({"state": "done" if ok else "failed",
                            "message": "" if ok else "无本地 PBF，建不出路网图", "progress": 1.0})
    except Exception as exc:  # noqa: BLE001
        with _REGION_JOBS_LOCK:
            job = _REGION_JOBS.get(job_id)
            if job is not None:
                job.update({"state": "failed", "message": f"建图失败: {exc}"})
    finally:
        with _WARM_LOCK:
            _WARM_INFLIGHT.pop(key, None)


@router.post("/planner/warm")
def planner_warm(payload: RouteWarmIn, request: Request) -> dict[str, object]:
    """异步预热走廊图（后台建图，不落盘）；秒回 job_id，前端轮询。"""
    archive = _archive(request)
    # 当前图已覆盖 → 直接就绪，不起后台任务（前端可立即规划）
    loop = _warm_loop(payload)
    points = _warm_points(payload)
    if archive.graph_ready_for(points, loop=loop):
        return {"ready": True}
    key = _warm_key(payload)
    with _WARM_LOCK:
        jid = _WARM_INFLIGHT.get(key)
        job = _REGION_JOBS.get(jid) if jid else None
        if job is not None and job.get("state") == "running":
            return {"job_id": jid, "deduped": True}
        job_id = uuid.uuid4().hex[:12]
        _REGION_JOBS[job_id] = {"state": "running", "message": "排队…", "progress": 0.0}
        _WARM_INFLIGHT[key] = job_id
    threading.Thread(target=_warm_worker, args=(job_id, key, archive, payload), daemon=True).start()
    return {"job_id": job_id, "deduped": False}


@router.get("/planner/warm/{job_id}")
def planner_warm_status(job_id: str) -> dict[str, object]:
    with _REGION_JOBS_LOCK:
        job = _REGION_JOBS.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return {"state": job["state"], "message": job.get("message") or "", "progress": job.get("progress") or 0.0}


@router.post("/planner/release")
def planner_release(request: Request) -> dict[str, object]:
    """释放进程内路网图（离开路书编辑器时调用，回收内存）。"""
    _archive(request).release_routing_graph()
    return {"ok": True}


@router.post("/planner/route-slope")
def plan_draft_route_slope(payload: RouteProfileIn, request: Request) -> dict[str, object]:
    """把路线拆成 ~120m 小段并给每段坡度%（用**本地** DEM，不走在线）。

    前端据此给规划出的路线按坡度着色（绿缓→红陡）。坐标不足/缺 DEM → 400。
    """
    line = payload.line or {}
    coords = line.get("coordinates") or []
    if len(coords) < 2:
        raise _bad(ValueError("line.coordinates 至少 2 个点"))
    archive = _archive(request)
    tiles = archive.root / "tmp" / "terrain_zxy"
    if not tiles.exists():
        raise _bad(ValueError("缺本地 DEM 瓦片，先跑 ./scripts/build-terrain.sh --download"))
    from .slope import route_grades

    return {"segments": route_grades([coords], tiles, step_m=120.0)}


@router.post("/planner/loop")
def plan_draft_loop(payload: RouteLoopIn, request: Request) -> dict[str, object]:
    """无状态环线规划（环线模式，不落库）：锚点 + 可选环绕中心/途经点 → 闭合环候选列表。

    center 带坐标 → 包围该点的最小环（绕景区/环湖）；否则无途经点=现成环、有途经点=闭合链。
    返回 {"candidates": [{line, distance_km, time_min}]}（闭合线；无环 → 空列表）。
    锚点缺坐标 / 无路网图 → 400。
    """
    try:
        candidates = _archive(request).loop_draft(
            payload.anchor.model_dump(),
            [w.model_dump() for w in payload.waypoints],
            [s.model_dump() for s in payload.stops],
            payload.manual_segments,
            mode=payload.mode,
            center=payload.center.model_dump() if payload.center else None,
        )
    except ValueError as exc:
        raise _bad(exc) from exc
    return {"candidates": candidates}


# ---- 切城市取数：确保底图瓦片就绪（后台任务 + 轮询进度；本地 PBF，不联网） ----
_REGION_JOBS: dict[str, dict[str, Any]] = {}
_REGION_JOBS_LOCK = threading.Lock()


def _region_job_worker(job_id: str, archive: Archive, city: dict[str, Any]) -> None:
    def progress(msg: str, frac: float) -> None:
        with _REGION_JOBS_LOCK:
            job = _REGION_JOBS.get(job_id)
            if job is not None:
                job["message"], job["progress"] = msg, frac

    try:
        # 先在后台解析目标（Geofabrik index fetch 可能慢到 ~30s，不阻塞 POST）
        progress("解析目标区域（Geofabrik 索引）…", 0.05)
        spec = build_spec(city)
        products = acquire_region(spec, archive.root, progress=progress)
        archive.region_id = spec.city_id  # 切到该规划区域（路网图下个请求按需重建）
        archive.release_routing_graph()  # 旧区域的路网图作废，释放内存
        with _REGION_JOBS_LOCK:
            job = _REGION_JOBS.get(job_id)
            if job is not None:
                job.update(
                    {
                        "state": "done",
                        "source": products.source,
                        "tiles_ready": bool(products.tiles_path),
                        "tiles_error": products.tiles_error,
                    }
                )
    except RegionUnavailable as exc:
        with _REGION_JOBS_LOCK:
            job = _REGION_JOBS.get(job_id)
            if job is not None:
                job.update({"state": "failed", "message": str(exc)})
    except Exception as exc:  # 兜底
        with _REGION_JOBS_LOCK:
            job = _REGION_JOBS.get(job_id)
            if job is not None:
                job.update({"state": "failed", "message": f"取数异常: {exc}"})


@router.post("/regions/ensure")
def region_ensure(payload: RegionEnsureIn, request: Request) -> dict[str, str]:
    """切城市取数：确保该区域的底图矢量瓦片就绪（本地 PBF），异步任务 + 轮询进度。

    解析与取数都在后台线程；POST 立即返回 job_id。完成后把 Archive.region_id 切到该区域，
    后续 /planner 按需在内存建图（不落盘）。
    """
    city = payload.city.model_dump()
    if not (city.get("lat") and city.get("lng")):
        raise _bad(ValueError("城市缺坐标"))
    job_id = uuid.uuid4().hex[:12]
    with _REGION_JOBS_LOCK:
        _REGION_JOBS[job_id] = {"state": "running", "message": "排队…", "progress": 0.0}
    threading.Thread(
        target=_region_job_worker, args=(job_id, _archive(request), city), daemon=True
    ).start()
    return {"job_id": job_id}


@router.get("/regions/ensure/{job_id}")
def region_ensure_status(job_id: str, request: Request) -> dict[str, object]:
    with _REGION_JOBS_LOCK:
        job = _REGION_JOBS.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return {
        "state": job["state"],
        "message": job.get("message") or "",
        "progress": job.get("progress") or 0.0,
        "source": job.get("source"),
        "tiles_ready": bool(job.get("tiles_ready")),
        "tiles_error": job.get("tiles_error"),
    }


# ---- 底图矢量瓦片：多区域并集 + 出框静默补切/按需下载 ----
# 同 grid cell 去重：cell → 在途 job_id（一次只跑一个；重复请求只订阅）
_TILES_INFLIGHT: dict[str, str] = {}
_TILES_INFLIGHT_LOCK = threading.Lock()


def _bbox_contains(outer: list[float] | tuple[float, ...], inner: tuple[float, ...]) -> bool:
    """(s,w,n,e) 包含判定。"""
    return outer[0] <= inner[0] and outer[1] <= inner[1] and outer[2] >= inner[2] and outer[3] >= inner[3]


def _tiles_job_set(job_id: str, **fields: Any) -> None:
    with _REGION_JOBS_LOCK:
        job = _REGION_JOBS.get(job_id)
        if job is not None:
            job.update(fields)


def _claim_cells(cells: list[str], job_id: str) -> tuple[list[str], str | None]:
    """占用尚未在途的格；返回 (占到的格, 若全在途则已有 job_id)。"""
    with _TILES_INFLIGHT_LOCK:
        free = [c for c in cells if c not in _TILES_INFLIGHT]
        if not free:
            return [], _TILES_INFLIGHT.get(cells[0])
        for c in free:
            _TILES_INFLIGHT[c] = job_id
        return free, None


def _release_cells(cells: list[str]) -> None:
    with _TILES_INFLIGHT_LOCK:
        for c in cells:
            _TILES_INFLIGHT.pop(c, None)


# 无本地 PBF 时统一的用户提示（前端据此 toast 引导去设置下载）
NO_PBF_MSG = "本地无该区域底图数据，请在「设置 → 离线地图数据」下载对应省份 PBF"


def _tiles_job_worker(
    job_id: str, root: Path, bbox: tuple[float, float, float, float], cells: list[str]
) -> None:
    def progress(msg: str, frac: float) -> None:
        _tiles_job_set(job_id, message=msg, progress=frac)

    try:
        # 只用本地 PBF（按 header bbox 找，认范围不认文件名）；**不下载**
        pbf = pbfstore.find_for_bbox(root, bbox)
        if pbf is None:
            _tiles_job_set(job_id, state="no_pbf", message=NO_PBF_MSG, progress=0.0)
            return
        tilebuild.slice_low_and_high(root, pbf, cells, progress=progress)
        _tiles_job_set(job_id, state="done", message="底图就绪", progress=1.0)
    except Exception as exc:  # 切片异常非致命（底图留白可重试）
        _tiles_job_set(job_id, state="failed", message=f"底图切片失败: {exc}")
    finally:
        _release_cells(cells)


@router.get("/tiles/coverage")
def tiles_coverage(request: Request) -> dict[str, object]:
    """当前并集覆盖（持久低档 + 会话临时高档）+ 总 bounds。"""
    return tileserver.read_coverage(_archive(request).root)


@router.post("/tiles/plan")
def tiles_plan(payload: TilePlanIn, request: Request) -> dict[str, object]:
    """底图只读规划（**不联网**）：该 bbox 是否已覆盖、本地有没有覆盖它的 PBF、会切哪些格。"""
    root = _archive(request).root
    if payload.bbox is None:
        return {
            "covered": True, "pbf_present": True, "covered_by_existing_pbf": True,
            "pbf_url": None, "est_bytes": None, "cells": [],
        }
    bbox = tuple(float(v) for v in payload.bbox[:4])
    cov = tileserver.read_coverage(root)
    ub = cov.get("bounds")
    covered = bool(ub and _bbox_contains(ub, bbox))
    pbf_present = pbfstore.find_for_bbox(root, bbox) is not None
    return {
        "covered": covered,
        "pbf_present": pbf_present,
        "covered_by_existing_pbf": pbf_present,
        "pbf_url": None,
        "est_bytes": None,
        "cells": tilebuild.cells_of_bbox(bbox),
    }


@router.post("/tiles/ensure")
def tiles_ensure(payload: TileEnsureIn, request: Request) -> dict[str, object]:
    """底图按需补切（异步任务）：用**本地** PBF 静默切低档+高档格；无本地 PBF → ``no_pbf``。

    ``payload.allow_download`` 已弃用（下载只能在 ``/api/pbf/download`` 手动触发），保留字段仅为兼容。
    """
    root = _archive(request).root
    if len(payload.bbox) < 4:
        raise _bad(ValueError("bbox 需 4 个数：south,west,north,east"))
    bbox = tuple(float(v) for v in payload.bbox[:4])
    cells = tilebuild.cells_of_bbox(bbox)
    if pbfstore.find_for_bbox(root, bbox) is None:  # 无本地 PBF → 不排队、直接引导去设置
        return {"job_id": None, "cells": cells, "deduped": False, "state": "no_pbf", "message": NO_PBF_MSG}
    job_id = uuid.uuid4().hex[:12]
    claimed, existing = _claim_cells(cells, job_id)
    if not claimed:  # 该区域已有在途任务 → 只订阅，不重复切
        return {"job_id": existing, "cells": cells, "deduped": True}
    with _REGION_JOBS_LOCK:
        _REGION_JOBS[job_id] = {"state": "running", "message": "排队…", "progress": 0.0}
    threading.Thread(
        target=_tiles_job_worker,
        args=(job_id, root, bbox, claimed),
        daemon=True,
    ).start()
    return {"job_id": job_id, "cells": cells, "deduped": False}


@router.get("/tiles/ensure/{job_id}")
def tiles_ensure_status(job_id: str, request: Request) -> dict[str, object]:
    with _REGION_JOBS_LOCK:
        job = _REGION_JOBS.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return {
        "state": job["state"],
        "message": job.get("message") or "",
        "progress": job.get("progress") or 0.0,
        "pbf_url": job.get("pbf_url"),
    }


# ---- PBF 管理：本地清单 / 解析 / 手动下载 / 删除（**下载的唯一入口**） ----
# 与 /tiles/ensure 明显不同：这里允许联网（下载），但只能由用户在设置页显式触发。

def _props_bbox(props: dict[str, Any] | None) -> tuple[float, float, float, float] | None:
    """Geofabrik extract properties.bbox（[minlon,minlat,maxlon,maxlat]）→ (s,w,n,e)。"""
    bb = (props or {}).get("bbox")
    if bb and len(bb) >= 4:
        return (float(bb[1]), float(bb[0]), float(bb[3]), float(bb[2]))
    return None


async def _pbf_resolve_target(
    query: str | None, bbox: list[float] | None
) -> tuple[dict[str, Any] | None, tuple[float, float, float, float] | None]:
    """(地名 | bbox) → (extract properties, bbox(s,w,n,e))；解析不出 → (None, None)。

    地名：先查**离线**城市表（``city_coords``），未命中再走在线 geocode；索引查询放到线程池，
    不阻塞事件循环。
    """
    center: tuple[float, float] | None = None
    if query and query.strip():
        hit = city_lookup(query.strip())
        center = hit  # 离线命中（如"成都"）→ 不联网
        if center is None:
            try:
                res = await geocode_online(query)
            except Exception:
                res = []
            if res:
                center = (float(res[0]["lat"]), float(res[0]["lng"]))
    elif bbox and len(bbox) >= 4:
        s, w, n, e = (float(v) for v in bbox[:4])
        center = ((s + n) / 2, (w + e) / 2)
    if center is None:
        return None, None
    props = await run_in_threadpool(resolve_extract, center[0], center[1])
    if not props:
        return None, None
    bb = _props_bbox(props) or (center[0], center[1], center[0], center[1])
    return props, bb


def _pbf_download_worker(
    job_id: str,
    root: Path,
    url: str,
    pbf_path: Path,
    bbox: tuple[float, float, float, float] | None,
    do_slice: bool,
    cells: list[str],
    overwrite: bool = False,
) -> None:
    def progress(msg: str, frac: float) -> None:
        _tiles_job_set(job_id, message=msg, progress=frac)

    try:
        if pbf_path.exists() and not overwrite:
            progress("本地已有该 PBF，跳过下载", 0.35)
        else:
            progress("下载 PBF…", 0.02)
            _http_download(pbf_path, url, lambda m, f: progress(m, 0.05 + 0.75 * f))
        if do_slice and bbox:
            tilebuild.slice_low_and_high(
                root, pbf_path, cells, progress=lambda m, f: progress(m, 0.82 + 0.18 * f)
            )
        _tiles_job_set(job_id, state="done", message="PBF 就绪", progress=1.0)
    except Exception as exc:
        _tiles_job_set(job_id, state="failed", message=f"PBF 下载/切片失败: {exc}")


def _spawn_pbf_job(
    root: Path,
    url: str,
    pbf_path: Path,
    bbox: tuple[float, float, float, float] | None,
    do_slice: bool,
    cells: list[str],
    overwrite: bool = False,
) -> dict[str, object]:
    """起一个 PBF 下载任务，返回 ``{job_id}``；进度查 ``GET /api/pbf/job/{job_id}``。"""
    job_id = uuid.uuid4().hex[:12]
    with _REGION_JOBS_LOCK:
        _REGION_JOBS[job_id] = {"state": "running", "message": "排队…", "progress": 0.0}
    threading.Thread(
        target=_pbf_download_worker,
        args=(job_id, root, url, pbf_path, bbox, do_slice, cells, overwrite),
        daemon=True,
    ).start()
    return {"job_id": job_id}


@router.get("/pbf")
def pbf_list(request: Request) -> dict[str, object]:
    """本地 PBF 清单（扫 ``<root>/pbf/**``，按 header bbox 记录，文件名不参与识别）。"""
    root = _archive(request).root
    return {"items": pbfstore.list_local(root), "root": str(root)}


@router.post("/pbf/resolve")
async def pbf_resolve(payload: PbfResolveIn, request: Request) -> dict[str, object]:
    """(地名 | bbox) → 目标 extract 信息（联网：地名→坐标 + Geofabrik 索引）。供设置页预览/取大小。"""
    root = _archive(request).root
    props, bb = await _pbf_resolve_target(payload.query, payload.bbox)
    if not props:
        raise _bad(ValueError("无法解析该区域（地名未匹配或 Geofabrik 索引不可达）"))
    local = pbfstore.find_for_bbox(root, bb) if bb else None
    return {
        "region": {
            "id": props.get("id"),
            "name": props.get("name") or props.get("id"),
            "bbox": list(bb) if bb else None,
        },
        "pbf_url": (props.get("urls") or {}).get("pbf"),
        "size_bytes": props.get("size"),
        "local_present": local is not None,
        "local_path": str(local.relative_to(root)) if local else None,
    }


@router.post("/pbf/download")
async def pbf_download(payload: PbfDownloadIn, request: Request) -> dict[str, object]:
    """**下载（新区域）**：解析 → 下载 →（可选）切底图。

    本地已覆盖该区域 → 400（请改用 ``POST /pbf/update`` 更新已有文件）。
    """
    root = _archive(request).root
    props, bb = await _pbf_resolve_target(payload.query, payload.bbox)
    if not props:
        raise _bad(ValueError("无法解析该区域（地名未匹配或 Geofabrik 索引不可达）"))
    url = (props.get("urls") or {}).get("pbf")
    if not url:
        raise _bad(ValueError("该区域无可用 PBF 下载地址"))
    if bb and pbfstore.find_for_bbox(root, bb) is not None:
        raise _bad(ValueError("本地已有该区域 PBF，请在列表中使用「更新」"))
    pbf_path = root / "pbf" / url.split("//", 1)[-1].lstrip("/")
    cells = tilebuild.cells_of_bbox(bb) if bb else []
    return _spawn_pbf_job(root, url, pbf_path, bb, bool(payload.slice and bb), cells)


@router.post("/pbf/update")
async def pbf_update(payload: PbfUpdateIn, request: Request) -> dict[str, object]:
    """**更新（已下载的 PBF）**：按该文件 header bbox 重新解析来源，**覆盖**下载回同一路径。"""
    root = _archive(request).root
    src = (root / payload.rel_path).resolve()
    if not src.is_relative_to(root.resolve()) or src.suffix != ".pbf" or not src.is_file():
        raise _bad(ValueError(f"非法 PBF 路径: {payload.rel_path}"))
    bb = pbfstore.read_pbf_bbox(src)
    if bb is None:
        raise _bad(ValueError("该 PBF 无 header bbox，无法定位下载来源"))
    center = ((bb[0] + bb[2]) / 2, (bb[1] + bb[3]) / 2)
    props = await run_in_threadpool(resolve_extract, center[0], center[1])
    url = ((props or {}).get("urls") or {}).get("pbf")
    if not url:
        raise _bad(ValueError("无法解析该 PBF 的下载来源（索引不可达或该区域无 extract）"))
    cells = tilebuild.cells_of_bbox(bb) if payload.slice else []
    return _spawn_pbf_job(root, url, src, bb, bool(payload.slice), cells, overwrite=True)


@router.get("/pbf/job/{job_id}")
def pbf_job_status(job_id: str, request: Request) -> dict[str, object]:
    with _REGION_JOBS_LOCK:
        job = _REGION_JOBS.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return {
        "state": job["state"],
        "message": job.get("message") or "",
        "progress": job.get("progress") or 0.0,
    }


@router.delete("/pbf")
def pbf_delete(payload: PbfDeleteIn, request: Request) -> dict[str, object]:
    """删除数据根内单个本地 PBF。"""
    try:
        pbfstore.delete(_archive(request).root, payload.rel_path)
    except ValueError as exc:
        raise _bad(exc) from exc
    return {"deleted": True}


@router.get("/tiles/{z}/{x}/{y}")
def serve_region_tile(z: int, x: int, y: int, request: Request) -> Response:
    """多区域并集 → 单张矢量瓦片（MVT）。

    坐标结构非法 → 400；未覆盖（并集内无该瓦片）→ **204**（MapLibre 当空层，不刷控制台报错）；
    命中 → MVT，浏览器缓存 ``max-age=86400``。
    """
    if z < 0 or z > 30:
        raise _bad(ValueError("非法 zoom"))
    n = 1 << z
    if not (0 <= x < n and 0 <= y < n):
        raise _bad(ValueError("非法瓦片坐标"))
    data = tileserver.router_for(_archive(request).root).tile(z, x, y)
    if data is None:
        return Response(status_code=204)
    return Response(
        data,
        media_type="application/vnd.mapbox-vector-tile",
        headers={"Cache-Control": "max-age=86400"},
    )


# ---- DEM 瓦片：惰性代理 + 有界 LRU 缓存（3D 地形 / 2D 山影共用） ----
@router.get("/dem/{z}/{x}/{y}")
def serve_dem_tile(z: int, x: int, y: int, request: Request) -> Response:
    """DEM 瓦片（terrarium，raw）。本地 raw → 缓存 → 在线。

    坐标非法 → 400；超出上游 zoom（z>15）→ 204；命中 → PNG（浏览器缓存 1 天）；
    离线且无缓存 → 平地占位 PNG（``DEM_FLAT_FALLBACK=0`` 时退回 204，避免 MapLibre
    raster-dem 对空 204 逐片报错刷屏）。
    """
    if z < 0 or z > 30:
        raise _bad(ValueError("非法 zoom"))
    n = 1 << z
    if not (0 <= x < n and 0 <= y < n):
        raise _bad(ValueError("非法瓦片坐标"))
    root = _archive(request).root
    if z > dem.DEM_UPSTREAM_MAX_ZOOM:
        return Response(status_code=204)
    data = dem.resolve_tile(root, z, x, y)
    if data is None:
        if dem.flat_fallback_enabled():
            return Response(
                dem.flat_tile_png(),
                media_type="image/png",
                headers={"Cache-Control": "no-store"},
            )
        return Response(status_code=204)
    return Response(data, media_type="image/png", headers={"Cache-Control": "max-age=86400"})


_DEM_PREFETCH_INFLIGHT: set[str] = set()
_DEM_PREFETCH_LOCK = threading.Lock()


def _dem_key(bbox: tuple[float, ...]) -> str:
    return ",".join(f"{v:.3f}" for v in bbox[:4])


def _dem_prefetch_worker(
    job_id: str, root: Path, bbox: tuple[float, float, float, float], minzoom: int, maxzoom: int
) -> None:
    def progress(done: int, total: int) -> None:
        with _REGION_JOBS_LOCK:
            job = _REGION_JOBS.get(job_id)
            if job is not None:
                job.update({"progress": (done / total) if total else 0.0, "message": f"{done}/{total} 瓦片"})

    try:
        res = dem.prefetch(root, bbox, minzoom, maxzoom, progress=progress)
        with _REGION_JOBS_LOCK:
            job = _REGION_JOBS.get(job_id)
            if job is not None:
                job.update({"state": "done", "progress": 1.0, "tiles": res["tiles"], "maxzoom": res["maxzoom"]})
    except Exception as exc:  # 兜底：预取失败不致命（后续视口仍会惰性取）
        with _REGION_JOBS_LOCK:
            job = _REGION_JOBS.get(job_id)
            if job is not None:
                job.update({"state": "failed", "message": f"预取失败: {exc}"})
    finally:
        with _DEM_PREFETCH_LOCK:
            _DEM_PREFETCH_INFLIGHT.discard(_dem_key(bbox))


@router.post("/dem/prefetch")
def dem_prefetch(payload: DemPrefetchIn, request: Request) -> dict[str, object]:
    """按 bbox 后台预取 DEM 瓦片（路线打开/规划后预热 3D；共用同一 LRU 缓存）。"""
    if len(payload.bbox) < 4:
        raise _bad(ValueError("bbox 需 4 个数：south,west,north,east"))
    bbox = tuple(float(v) for v in payload.bbox[:4])
    minzoom = max(0, min(int(payload.minzoom), dem.DEM_UPSTREAM_MAX_ZOOM))
    maxzoom = max(minzoom, min(int(payload.maxzoom), dem.DEM_UPSTREAM_MAX_ZOOM))
    total = dem.count_prefetch(bbox, minzoom, maxzoom)
    key = _dem_key(bbox)
    with _DEM_PREFETCH_LOCK:
        if key in _DEM_PREFETCH_INFLIGHT:
            return {"deduped": True, "tiles": total}
        _DEM_PREFETCH_INFLIGHT.add(key)
    job_id = uuid.uuid4().hex[:12]
    with _REGION_JOBS_LOCK:
        _REGION_JOBS[job_id] = {"state": "running", "message": "排队…", "progress": 0.0}
    threading.Thread(
        target=_dem_prefetch_worker,
        args=(job_id, _archive(request).root, bbox, minzoom, maxzoom),
        daemon=True,
    ).start()
    return {"job_id": job_id, "tiles": total, "deduped": False}


@router.get("/dem/prefetch/{job_id}")
def dem_prefetch_status(job_id: str, request: Request) -> dict[str, object]:
    with _REGION_JOBS_LOCK:
        job = _REGION_JOBS.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return {
        "state": job["state"],
        "message": job.get("message") or "",
        "progress": job.get("progress") or 0.0,
        "tiles": job.get("tiles"),
        "maxzoom": job.get("maxzoom"),
    }


@router.post("/routebooks/import", status_code=201)
async def import_routebook(request: Request, file: UploadFile = File(...)) -> dict[str, object]:
    """导入路书包 → 新建一本（同名不覆盖，S6）。"""
    archive = _archive(request)
    tmp = archive.root / "tmp" / f"routebook_{file.filename or 'import.zip'}"
    tmp.parent.mkdir(parents=True, exist_ok=True)
    with tmp.open("wb") as out:
        while chunk := await file.read(1024 * 1024):
            out.write(chunk)
    await file.close()
    try:
        return archive.import_routebook(tmp)
    except ValueError as exc:
        raise _bad(exc) from exc
    finally:
        tmp.unlink(missing_ok=True)


@router.get("/routebooks/{routebook_id}/export")
def export_routebook(routebook_id: int, request: Request) -> FileResponse:
    archive = _archive(request)
    try:
        dest = archive.export_routebook(routebook_id)
    except ValueError as exc:
        raise _bad(exc) from exc
    return FileResponse(dest, media_type="application/zip", filename=dest.name)


@router.get("/routebooks/{routebook_id}/export.gpx")
def export_routebook_gpx(routebook_id: int, request: Request) -> Response:
    """路书 → GPX 1.1 `<rte>`（给两步路/OsmAnd/Garmin/高德导入）。"""
    archive = _archive(request)
    try:
        xml_text = archive.export_routebook_gpx(routebook_id)
    except ValueError as exc:
        raise _bad(exc) from exc
    return Response(
        xml_text,
        media_type="text/xml",
        headers={"Content-Disposition": 'attachment; filename="routebook.gpx"'},
    )


@router.get("/routebooks/{routebook_id}/nav")
def routebook_nav(routebook_id: int, request: Request) -> dict[str, object]:
    """路书导航交接三件套（腾讯/高德深链 + 文本兜底）。"""
    archive = _archive(request)
    try:
        return archive.routebook_nav(routebook_id)
    except ValueError as exc:
        raise _bad(exc) from exc


@router.delete("/routebooks/{routebook_id}", status_code=204)
def delete_routebook(routebook_id: int, request: Request) -> None:
    try:
        _archive(request).delete_routebook(routebook_id)
    except ValueError as exc:
        raise _bad(exc) from exc


@router.post("/trips/{trip_id}/legs", status_code=201)
def create_leg(trip_id: int, payload: LegIn, request: Request) -> dict[str, object]:
    try:
        return _archive(request).create_leg(
            trip_id,
            from_text=payload.from_text,
            to_text=payload.to_text,
            mode=payload.mode,
            depart_local=payload.depart_local,
            arrive_local=payload.arrive_local,
            tz=payload.tz,
            note=payload.note,
            sort_order=payload.sort_order,
            price=payload.price,
        )
    except ValueError as exc:
        raise _bad(exc) from exc


@router.get("/trips/{trip_id}/legs")
def list_legs(trip_id: int, request: Request) -> list[dict[str, object]]:
    return _archive(request).list_legs(trip_id)


@router.patch("/legs/{leg_id}")
def update_leg(leg_id: int, payload: LegPatch, request: Request) -> dict[str, object]:
    fields = {k: v for k, v in payload.model_dump().items() if v is not None}
    try:
        return _archive(request).update_leg(leg_id, fields)
    except ValueError as exc:
        raise _bad(exc) from exc


@router.get("/backup")
def export_backup(request: Request) -> FileResponse:
    archive = _archive(request)
    dest = archive.root / "exports" / "travel-footprints-backup.zip"
    archive.export_to(dest)
    return FileResponse(dest, media_type="application/zip", filename="travel-footprints-backup.zip")


@router.post("/restore")
async def restore_backup(request: Request, file: UploadFile = File(...)) -> dict[str, object]:
    archive = _archive(request)
    tmp = Path(archive.root) / "tmp" / "restore.zip"
    with tmp.open("wb") as out:
        while chunk := await file.read(1024 * 1024):
            out.write(chunk)
    await file.close()
    try:
        return archive.restore_from(tmp)
    except ValueError as exc:
        raise _bad(exc) from exc
    finally:
        tmp.unlink(missing_ok=True)
