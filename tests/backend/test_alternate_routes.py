"""备选路线（avoid-penalty 重跑 A*）：store 层 + API 层契约。

greenway_graph：提升 S→R→E（tertiary 2.5km）与 S→G1→G2→E（cycleway 9km）
两条可选路径——基线走公路，避让后改走绿道。
"""

from __future__ import annotations

import json

import pytest

from travel.store import Archive

S = {"name": "S", "lat": 30.0, "lng": 100.0, "pos_kind": "exact"}
E = {"name": "E", "lat": 30.0, "lng": 100.03, "pos_kind": "exact"}

DRAWN = {"type": "LineString", "coordinates": [[100.0, 30.0], [100.06, 30.0]]}


def _km(cands):
    return [c["distance_km"] for c in cands]


def _coords(cands):
    return [[(round(c2[1], 4), round(c2[0], 4)) for c2 in c["line"]["coordinates"]] for c in cands]


# ---------- store 层 ----------


def test_alternate_routes_returns_baseline_plus_distinct(archive_with_graph: Archive):
    book = archive_with_graph.create_routebook(
        "骑行", mode="cycling", points=[S, E]
    )
    cands = archive_with_graph.alternate_routes(book["id"], count=3)
    assert _km(cands)[:2] == [2.5, 9.0]
    assert _coords(cands)[:2] == [
        [(30.0, 100.0), (30.0, 100.015), (30.0, 100.03)],  # S→R→E 公路基线
        [(30.0, 100.0), (30.0, 100.01), (30.0, 100.02), (30.0, 100.03)],  # S→G1→G2→E 绿道
    ]


def test_alternate_routes_returns_baseline_plus_distinct(archive_with_graph: Archive):
    book = archive_with_graph.create_routebook(
        "骑行", mode="cycling", points=[S, E]
    )
    cands = archive_with_graph.alternate_routes(book["id"], count=3)
    assert _km(cands)[:2] == [2.5, 9.0]
    assert _coords(cands)[:2] == [
        [(30.0, 100.0), (30.0, 100.015), (30.0, 100.03)],  # S→R→E 公路基线
        [(30.0, 100.0), (30.0, 100.01), (30.0, 100.02), (30.0, 100.03)],  # S→G1→G2→E 绿道
    ]
    # 每条候选都带「沿途关键点」：前端切换备选零请求秒换标注（greenway 图无名街/侧车 → 空列表）
    assert all(c.get("landmarks") == [] for c in cands)


def test_alternate_routes_quality_follows_book_mode(archive_with_graph: Archive):
    """星级是骑行口径：骑行书**不传 mode** 也要带上（eff_mode），自驾书不带。

    不传 mode 时若按入参（None）判，骑行书会静默漏掉星级。
    """
    cyc = archive_with_graph.create_routebook("骑行", mode="cycling", points=[S, E])
    cyc_cands = archive_with_graph.alternate_routes(cyc["id"])  # 不传 mode
    assert all("quality" in c for c in cyc_cands)
    assert all(c["quality"]["stars"] in range(1, 6) for c in cyc_cands)

    drive = archive_with_graph.create_routebook("自驾", mode="driving", points=[S, E])
    drive_cands = archive_with_graph.alternate_routes(drive["id"])
    assert all("quality" not in c for c in drive_cands)


def test_plan_draft_alternatives_marks_landmarks(archive_with_graph: Archive):
    """无状态备选端点的候选同样逐条带 landmarks（编辑器草稿与已存在共用该端点）。"""
    cands = archive_with_graph.plan_draft_alternatives([S, E], None, None, mode="cycling", count=3)
    assert len(cands) >= 2
    assert all("landmarks" in c for c in cands)
    assert all(isinstance(c["landmarks"], list) for c in cands)


def test_alternate_routes_does_not_persist(archive_with_graph: Archive):
    book = archive_with_graph.create_routebook("骑行", mode="cycling", points=[S, E])
    before = archive_with_graph.get_routebook(book["id"])["geometry"]
    archive_with_graph.alternate_routes(book["id"], count=3)
    after = archive_with_graph.get_routebook(book["id"])["geometry"]
    assert before == after  # 仅预览，不落库


def test_alternate_routes_override_refused(archive_with_graph: Archive):
    book = archive_with_graph.create_routebook("x", points=[S, E])
    archive_with_graph.update_routebook(
        book["id"], {"geometry_source": "override", "geometry_json": json.dumps(DRAWN)}
    )
    with pytest.raises(ValueError, match="覆盖"):
        archive_with_graph.alternate_routes(book["id"])


def test_alternate_routes_no_graph_fails(archive: Archive):
    book = archive.create_routebook("x", points=[S, E])
    with pytest.raises(ValueError, match="无可用路网图"):
        archive.alternate_routes(book["id"])


def test_alternate_routes_less_than_two_points_fails(archive_with_graph: Archive):
    book = archive_with_graph.create_routebook("x", points=[S])
    with pytest.raises(ValueError, match="坐标点不足"):
        archive_with_graph.alternate_routes(book["id"])


def test_alternate_routes_unknown_book_fails(archive_with_graph: Archive):
    with pytest.raises(ValueError, match="路书不存在"):
        archive_with_graph.alternate_routes(99999)


# ---------- API 层 ----------


def test_alternatives_api_happy_path(client_with_graph):
    # greenway_graph 里绿道 9km 只在 cycling 权重下才有竞争力（driving 下 27 代价 >> 基线 3）
    book = client_with_graph.post(
        "/api/routebooks", json={"name": "骑行", "mode": "cycling", "points": [S, E]}
    ).json()
    r = client_with_graph.post(f"/api/routebooks/{book['id']}/alternatives?count=3")
    assert r.status_code == 200
    data = r.json()
    assert set(data) == {"candidates"}
    cands = data["candidates"]
    assert len(cands) >= 2
    # 沿途关键点 + 骑行星级随候选一起返回（前端切换备选零请求秒换标注与星级）
    assert set(cands[0]) == {"line", "distance_km", "time_min", "landmarks", "quality"}
    assert isinstance(cands[0]["landmarks"], list)
    assert cands[0]["quality"]["stars"] in range(1, 6)
    assert cands[0]["line"]["type"] == "LineString"
    assert _km(cands)[:2] == [2.5, 9.0]


def test_alternatives_api_count_bounds(client_with_graph):
    book = client_with_graph.post("/api/routebooks", json={"name": "x", "points": [S, E]}).json()
    assert client_with_graph.post(f"/api/routebooks/{book['id']}/alternatives?count=0").status_code == 422
    assert client_with_graph.post(f"/api/routebooks/{book['id']}/alternatives?count=6").status_code == 422
    assert client_with_graph.post(f"/api/routebooks/{book['id']}/alternatives?count=1").status_code == 200


def test_alternatives_api_override_400(client_with_graph):
    book = client_with_graph.post("/api/routebooks", json={"name": "x", "points": [S, E]}).json()
    client_with_graph.patch(
        f"/api/routebooks/{book['id']}",
        json={"geometry_source": "override", "geometry_json": json.dumps(DRAWN)},
    )
    r = client_with_graph.post(f"/api/routebooks/{book['id']}/alternatives")
    assert r.status_code == 400
    assert "覆盖" in r.json()["detail"]


def test_alternatives_api_no_graph_400(client):
    book = client.post("/api/routebooks", json={"name": "x", "points": [S, E]}).json()
    r = client.post(f"/api/routebooks/{book['id']}/alternatives")
    assert r.status_code == 400
    assert "无可用路网图" in r.json()["detail"]