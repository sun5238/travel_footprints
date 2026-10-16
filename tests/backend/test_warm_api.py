"""Pi: 异步预热端点（/planner/warm 就已绪快判 + 轮询）。"""

from __future__ import annotations

import time

S = {"name": "S", "lat": 30.0, "lng": 100.0, "pos_kind": "exact"}
E = {"name": "E", "lat": 30.0, "lng": 100.03, "pos_kind": "exact"}


def test_warm_ready_when_graph_covers(client_with_graph):
    """点落在已注入图内 → 直接就绪（不起后台任务）。"""
    r = client_with_graph.post("/api/planner/warm", json={"mode": "cycling", "points": [S, E]})
    assert r.status_code == 200
    assert r.json() == {"ready": True}


def test_warm_uncovered_no_pbf_fails(client_with_graph):
    """点远离当前图且无本地 PBF → 起任务并最终 failed。"""
    pts = [{"name": "A", "lat": 23.1, "lng": 113.3, "pos_kind": "exact"},
           {"name": "B", "lat": 23.2, "lng": 113.4, "pos_kind": "exact"}]
    r = client_with_graph.post("/api/planner/warm", json={"mode": "cycling", "points": pts})
    assert r.status_code == 200
    data = r.json()
    assert data.get("ready") is not True and data.get("job_id")
    job_id = data["job_id"]
    for _ in range(50):
        st = client_with_graph.get(f"/api/planner/warm/{job_id}").json()
        if st["state"] != "running":
            break
        time.sleep(0.05)
    assert st["state"] == "failed"
    assert "建不出" in st["message"]


def test_warm_status_unknown_404(client_with_graph):
    assert client_with_graph.get("/api/planner/warm/nope").status_code == 404


def test_warm_loop_anchor_uncovered_starts_job(client_with_graph):
    """环线环框（锚点±半径）大于当前小图 → 起后台任务（不误报就绪）。"""
    r = client_with_graph.post("/api/planner/warm", json={"mode": "cycling", "anchor": S})
    assert r.status_code == 200
    data = r.json()
    assert data.get("ready") is not True and data.get("job_id")