"""路书「复制新建」：store 层 + API 层（几何/里程/环线/选路微调原样带过）。"""

from __future__ import annotations

import json

import pytest

from travel.store import Archive

S = {"name": "S", "lat": 30.0, "lng": 100.0, "pos_kind": "exact"}
E = {"name": "E", "lat": 30.0, "lng": 100.03, "pos_kind": "exact"}
STOP = {"name": "映秀充电站", "lat": 31.05, "lng": 103.56, "pos_kind": "exact",
        "stop_type": "charging", "stop_note": "国网 8 桩"}


def test_duplicate_copies_points_geometry_and_mileage(archive_with_graph: Archive):
    book = archive_with_graph.create_routebook(
        "骑行", mode="cycling", points=[S, E], stops=[STOP]
    )
    archive_with_graph.recalc_routebook(book["id"])
    created = archive_with_graph.duplicate_routebook(book["id"])
    assert created["id"] != book["id"]
    assert created["name"] == "骑行 副本"
    assert created["mode"] == "cycling"
    assert created["geometry"]["source"] == "engine"
    assert created["geometry"]["geojson"] is not None
    # 里程/预估时间/停靠精确带过（与源书一致）
    src = archive_with_graph.get_routebook(book["id"])
    assert created["mileage_km"] == src["mileage_km"] and created["mileage_manual"] is False
    assert created["duration_min"] == src["duration_min"]
    assert len(created["stops"]) == 1 and created["stops"][0]["stop_type"] == "charging"
    assert [p["name"] for p in created["points"]] == ["S", "E"]
    # 原件不受影响，且是两本
    assert src["name"] == "骑行"
    assert len(archive_with_graph.list_routebooks()) == 2


def test_duplicate_preserves_loop_and_center(archive_with_graph: Archive):
    """环线标记 + 环绕中心随复制保留（反推已删，避免降级成普通线）。"""
    center = {"name": "黑龙滩", "lat": 30.035, "lng": 104.125}
    book = archive_with_graph.create_routebook(
        "环湖", mode="cycling", points=[S], loop=True, loop_center=json.dumps(center)
    )
    created = archive_with_graph.duplicate_routebook(book["id"])
    assert created["loop"] is True
    assert created["loop_center"] == center


def test_duplicate_preserves_manual_segments(archive_with_graph: Archive):
    book = archive_with_graph.create_routebook(
        "骑行", mode="cycling", points=[S, E]
    )
    seg = {"0-1": {"line": [[100.0, 30.0], [100.01, 30.0]]}}
    archive_with_graph.update_routebook(book["id"], {"manual_segments": json.dumps(seg)})
    created = archive_with_graph.duplicate_routebook(book["id"])
    assert created["manual_segments"] == seg


def test_duplicate_missing_raises(archive_with_graph: Archive):
    with pytest.raises(ValueError, match="路书不存在"):
        archive_with_graph.duplicate_routebook(999999)


def test_duplicate_api_creates_book(client_with_graph):
    book = client_with_graph.post(
        "/api/routebooks", json={"name": "骑行", "mode": "cycling", "points": [S, E]}
    ).json()
    client_with_graph.post(f"/api/routebooks/{book['id']}/recalc")
    resp = client_with_graph.post(f"/api/routebooks/{book['id']}/duplicate")
    assert resp.status_code == 201
    created = resp.json()
    assert created["name"] == "骑行 副本"
    assert created["geometry"]["geojson"] is not None
    assert len(client_with_graph.get("/api/routebooks").json()) == 2


def test_duplicate_api_missing_400(client):
    resp = client.post("/api/routebooks/999999/duplicate")
    assert resp.status_code == 400
    assert "路书不存在" in resp.json()["detail"]