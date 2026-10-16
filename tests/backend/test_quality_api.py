"""Pi: 质量评分的 HTTP 缝合（/planner/profile 带 quality + /routebooks/{id}/quality）。"""

from __future__ import annotations

import json
from pathlib import Path

from travel.poi_sidecar import build_grid

# 沿 greenway_graph 的真实边（节点 0→1→2），否则相邻坐标反查不到边、无可用维度。
LINE = {"type": "LineString", "coordinates": [[100.0, 30.0], [100.015, 30.0], [100.03, 30.0]]}
S = {"name": "S", "lat": 30.0, "lng": 100.0, "pos_kind": "exact"}
E = {"name": "E", "lat": 30.0, "lng": 100.03, "pos_kind": "exact"}


def test_planner_profile_includes_quality(client_with_graph):
    r = client_with_graph.post("/api/planner/profile", json={"line": LINE})
    assert r.status_code == 200
    q = r.json()["quality"]
    assert q["stars"] is not None and 1 <= q["stars"] <= 5
    # 无侧车 → 风景维剔除；greenway_graph 边无 surface/safety → ①②剔除（降级不报错）
    assert q["dimensions"]["scenery"]["available"] is False
    assert q["confidence"] < 1.0


def test_routebook_quality_endpoint(client_with_graph):
    created = client_with_graph.post("/api/routebooks", json={"name": "q", "points": [S, E]})
    bid = created.json()["id"]
    client_with_graph.post(f"/api/routebooks/{bid}/recalc")
    r = client_with_graph.get(f"/api/routebooks/{bid}/quality")
    assert r.status_code == 200
    assert 1 <= r.json()["stars"] <= 5


def test_routebook_quality_missing_is_400(client_with_graph):
    assert client_with_graph.get("/api/routebooks/999999/quality").status_code == 400


def test_sidecar_enables_scenery_dimension(client_with_graph, data_root: Path):
    feats = [{"g": "scenery", "k": "area", "cat": "park",
              "c": [[99.99, 29.99], [100.04, 29.99], [100.04, 30.01], [99.99, 30.01], [99.99, 29.99]]}]
    p = data_root / "regions" / "chengdu" / "poi.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({
        "v": 1, "bbox": [29.0, 99.0, 31.0, 101.0], "cell_deg": 0.05,
        "grid": build_grid(feats, 0.05), "features": feats,
    }), encoding="utf-8")
    r = client_with_graph.post("/api/planner/profile", json={"line": LINE})
    q = r.json()["quality"]
    assert q["dimensions"]["scenery"]["available"] is True
    assert q["dimensions"]["scenery"]["score"] > 0