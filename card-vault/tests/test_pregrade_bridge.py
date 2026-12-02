# -*- coding: utf-8 -*-
"""AI 预评级与送评 ROI 测算桥接测试。"""

from app.pregrade_bridge import compute_grading_roi


def test_compute_grading_roi_worth_it():
    roi = compute_grading_roi(raw_price=1000, psa10_price=2800, grading_fee=350, gem_rate=0.6)
    assert roi["available"] is True
    assert roi["worth_grading"] is True
    assert roi["multiplier"] == 2.8
    assert roi["net_if_10"] == 1450.0
    assert roi["expected_value"] > 0


def test_compute_grading_roi_not_worth_it():
    roi = compute_grading_roi(raw_price=1000, psa10_price=1100, grading_fee=300, gem_rate=0.5)
    assert roi["available"] is True
    assert roi["worth_grading"] is False
    assert roi["net_if_10"] == -200.0


def test_compute_grading_roi_missing_price():
    roi = compute_grading_roi(raw_price=0, psa10_price=2000)
    assert roi["available"] is False


def test_pregrade_endpoint_contract(client):
    card_id = client.post("/api/cards", data={
        "sport": "篮球",
        "player": "文班亚马",
        "year_set": "2023-24 Panini Prizm",
        "card_type": "Base",
        "est_raw_price": "1000",
    }).json()["card_id"]

    res = client.post(f"/api/cards/{card_id}/pregrade")
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "success"
    assert "pregrade" in body
    assert "roi" in body


def test_try_run_grading_lab_real_engine(tmp_path):
    import os
    import sys
    import cv2
    from app.pregrade_bridge import _try_run_grading_lab

    lab_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "grading-lab"))
    sys.path.insert(0, lab_root)
    from tests.synthetic import make_card

    front_path = tmp_path / "synthetic_front.jpg"
    cv2.imwrite(str(front_path), make_card(52.0, 50.0, seed=7).image)

    res = _try_run_grading_lab(str(front_path), None)
    assert res is not None
    assert res["source"] == "grading_lab"
    assert 0 < res["overall_score"] <= 10.0


def test_pregrade_persists_and_leaderboard(client):
    card_id = client.post("/api/cards", data={
        "sport": "篮球",
        "player": "东契奇",
        "year_set": "2018-19 Panini Prizm",
        "card_type": "Silver",
        "est_raw_price": "2000",
    }).json()["card_id"]

    res = client.post(f"/api/cards/{card_id}/pregrade")
    assert res.status_code == 200

    lb = client.get("/api/pregrade/leaderboard?limit=10")
    assert lb.status_code == 200
    body = lb.json()
    assert body["status"] == "success"
    assert any(item["card_id"] == card_id for item in body["items"])
