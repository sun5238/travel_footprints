"""路书计算快照落库（v8 stats_json）：几何变化时写入、未变不重算、列表零重算展示。

快照含 elevation（本地 DEM 剖面/坡度/难度）与 quality（骑行星级）；
本地无 DEM / 无图 → 对应部分缺省，绝不在线反查。
"""

from __future__ import annotations

import json

S = {"name": "S", "lat": 30.0, "lng": 100.0, "pos_kind": "exact"}
E = {"name": "E", "lat": 30.0, "lng": 100.03, "pos_kind": "exact"}
LINE1 = json.dumps({"type": "LineString", "coordinates": [[100.0, 30.0], [100.03, 30.0]]})
# 与 LINE1 不同的线（几何"真的变了"的判据）
LINE2 = json.dumps({"type": "LineString", "coordinates": [[100.0, 30.0], [100.015, 30.0], [100.03, 30.0]]})


def _create(client, **extra):
    payload = {"name": "x", "mode": "driving", "points": [S, E]}
    payload.update(extra)
    return client.post("/api/routebooks", json=payload).json()


def test_stats_written_when_geometry_changes(client):
    """PATCH 带新几何 → 写入快照（无本地 DEM → 只有 computed_epoch，绝不在保存时联网）。"""
    book = _create(client)
    # 建书（无几何）→ 无快照
    assert client.get(f"/api/routebooks/{book['id']}").json()["stats"] is None
    resp = client.patch(
        f"/api/routebooks/{book['id']}",
        json={"geometry_json": LINE1, "geometry_source": "engine", "mileage_km": 3.0},
    )
    assert resp.status_code == 200
    stats = resp.json()["stats"]
    assert stats is not None and stats["computed_epoch"] > 0
    # 测试环境无本地 DEM → elevation 不落（None / 缺键都算"无高程"）
    assert not stats.get("elevation")
    # driving 书不评骑行星级
    assert "quality" not in stats


def test_stats_not_recomputed_when_geometry_unchanged(client):
    """保存每回都带 geometry_json，但线没变 → 快照不重算（epoch 不变）。"""
    book = _create(client)
    first = client.patch(
        f"/api/routebooks/{book['id']}",
        json={"geometry_json": LINE1, "geometry_source": "engine", "mileage_km": 3.0},
    ).json()
    again = client.patch(
        f"/api/routebooks/{book['id']}",
        json={
            "name": "改名了",
            "geometry_json": LINE1,
            "geometry_source": "engine",
            "mileage_km": 3.0,
        },
    ).json()
    assert again["name"] == "改名了"
    assert again["stats"]["computed_epoch"] == first["stats"]["computed_epoch"], "同几何不该重算"
    # 线真变了 → 重算（epoch 前进）
    third = client.patch(
        f"/api/routebooks/{book['id']}",
        json={"geometry_json": LINE2, "geometry_source": "engine"},
    ).json()
    assert third["stats"]["computed_epoch"] > first["stats"]["computed_epoch"]


def test_list_carries_stats_without_recompute(client):
    """列表 header 带同一份快照（列表/详情一物两用，前端零重算展示）。"""
    book = _create(client)
    patched = client.patch(
        f"/api/routebooks/{book['id']}",
        json={"geometry_json": LINE1, "geometry_source": "engine"},
    ).json()
    listed = client.get("/api/routebooks").json()
    assert len(listed) == 1
    assert listed[0]["stats"] == patched["stats"]


def test_recalc_writes_quality_snapshot(client_with_graph):
    """重算（图已在手边）→ 快照连骑行星级一起落库，列表秒出无需再评。"""
    book = _create(client_with_graph, mode="cycling", name="cx")
    resp = client_with_graph.post(f"/api/routebooks/{book['id']}/recalc")
    assert resp.status_code == 200
    stats = client_with_graph.get(f"/api/routebooks/{book['id']}").json()["stats"]
    assert stats is not None
    q = stats.get("quality")
    assert q and q["stars"] is not None and 1 <= q["stars"] <= 5
    # 列表也带上（顺手即得）
    listed = client_with_graph.get("/api/routebooks").json()
    assert listed[0]["stats"]["quality"]["stars"] == q["stars"]


def test_stats_snapshot_landmarks(client_with_graph):
    """快照带「沿途关键点」键：图就绪（不现建）→ 落库算一份；greenway 图无名街/无侧车 → 空列表。

    预览页/再次打开直接吃库里的 landmarks 秒出标注，不再等剖面端点重算。
    """
    book = _create(client_with_graph, mode="cycling", name="lm")
    resp = client_with_graph.patch(
        f"/api/routebooks/{book['id']}",
        json={"geometry_json": LINE1, "geometry_source": "engine", "mileage_km": 3.0},
    )
    assert resp.status_code == 200
    stats = resp.json()["stats"]
    assert "landmarks" in stats and isinstance(stats["landmarks"], list)
    # 无图环境：保存绝不现建图，landmarks 空列表（有键、不出网、不阻塞保存）


def test_stats_landmarks_empty_without_graph(client):
    book = _create(client, mode="cycling", name="lm0")
    resp = client.patch(
        f"/api/routebooks/{book['id']}",
        json={"geometry_json": LINE1, "geometry_source": "engine", "mileage_km": 3.0},
    )
    assert resp.status_code == 200
    assert resp.json()["stats"]["landmarks"] == []


def test_stats_survive_other_patches(client):
    """只改点集/环线（不动几何）→ 已有快照原样保留。"""
    book = _create(client)
    with_stats = client.patch(
        f"/api/routebooks/{book['id']}",
        json={"geometry_json": LINE1, "geometry_source": "engine"},
    ).json()
    after = client.patch(
        f"/api/routebooks/{book['id']}",
        json={"loop": True, "points": [S]},
    ).json()
    assert after["stats"] == with_stats["stats"]