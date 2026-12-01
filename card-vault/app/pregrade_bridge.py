# -*- coding: utf-8 -*-
"""AI 预评级与送评 ROI 测算桥接模块。

将 grading-lab 的透视矫正、居中度测量与四层评分能力桥接进 card-vault，
并结合实盘裸卡/PSA 10 价格计算「值不值得送评」ROI 经济账。
"""

from __future__ import annotations

import logging
import os
import sys
from typing import Any, Dict, Optional

logger = logging.getLogger("pregrade_bridge")


def compute_grading_roi(
    raw_price: float,
    psa10_price: float,
    grading_fee: float = 250.0,
    gem_rate: float = 0.55,
) -> Dict[str, Any]:
    """计算送评经济账（支持任意同币种，默认人民币/美元按传入值计算）。"""
    raw = max(0.0, float(raw_price or 0))
    p10 = max(0.0, float(psa10_price or 0))
    fee = max(0.0, float(grading_fee or 0))
    rate = min(1.0, max(0.0, float(gem_rate if gem_rate is not None else 0.55)))

    if raw <= 0 or p10 <= 0:
        return {
            "available": False,
            "reason": "缺少裸卡或 PSA 10 参考价，暂无法测算送评 ROI",
            "raw_price": raw,
            "psa10_price": p10,
            "grading_fee": fee,
            "gem_rate": rate,
        }

    multiplier = round(p10 / raw, 2)
    net_if_10 = round(p10 - raw - fee, 2)
    net_if_miss = round(-fee, 2)
    expected_value = round(rate * net_if_10 + (1.0 - rate) * net_if_miss, 2)
    worth_grading = expected_value > 0 and net_if_10 > 0

    if worth_grading:
        verdict = "值得送评"
    elif net_if_10 <= 0:
        verdict = "不建议送评（10分也难回本）"
    else:
        verdict = "谨慎送评（期望收益为负）"

    return {
        "available": True,
        "worth_grading": worth_grading,
        "verdict": verdict,
        "raw_price": round(raw, 2),
        "psa10_price": round(p10, 2),
        "multiplier": multiplier,
        "grading_fee": round(fee, 2),
        "gem_rate": round(rate, 4),
        "net_if_10": net_if_10,
        "net_if_miss": net_if_miss,
        "expected_value": expected_value,
    }


def _try_run_grading_lab(front_path: Optional[str], back_path: Optional[str]) -> Optional[Dict[str, Any]]:
    """尝试调用同仓库 grading-lab/app/pipeline.py；不可用或无图时返回 None。"""
    if not front_path or not os.path.exists(front_path):
        return None
    lab_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "grading-lab"))
    if not os.path.isdir(lab_root):
        return None
    if lab_root not in sys.path:
        sys.path.insert(0, lab_root)
    try:
        import cv2
        from app.pipeline import analyze  # type: ignore

        front_img = cv2.imread(front_path)
        if front_img is None:
            return None
        back_img = cv2.imread(back_path) if (back_path and os.path.exists(back_path)) else None
        res = analyze(front_img, back_img, signals=[])
        rpt = res.report
        return {
            "source": "grading_lab",
            "overall_score": round(float(getattr(rpt, "overall_score", 0) or 0), 2),
            "centering_score": round(float(getattr(rpt, "centering_score", 0) or 0), 2),
            "corners_score": round(float(getattr(rpt, "corners_score", 0) or 0), 2),
            "edges_score": round(float(getattr(rpt, "edges_score", 0) or 0), 2),
            "surface_score": round(float(getattr(rpt, "surface_score", 0) or 0), 2),
            "psa_est": getattr(rpt, "psa_estimate", None),
            "bgs_est": getattr(rpt, "bgs_estimate", None),
            "tag_est": getattr(rpt, "tag_estimate", None),
        }
    except Exception as exc:
        logger.debug("grading-lab 调用跳过，使用降级预评：%s", exc)
        return None


def attach(ns: Dict[str, Any]) -> Dict[str, Any]:
    """将 /api/cards/{card_id}/pregrade 路由挂载到 FastAPI app。"""
    app = ns.get("app")
    get_db = ns.get("get_db")
    if app is None or get_db is None:
        return {"status": "skipped", "reason": "missing app or get_db"}

    existing = {getattr(r, "path", "") for r in app.routes}
    if "/api/cards/{card_id}/pregrade" in existing:
        return {"status": "already"}

    from fastapi import APIRouter, HTTPException, Query

    router = APIRouter()

    @router.post("/api/cards/{card_id}/pregrade")
    def pregrade_card(
        card_id: str,
        grading_fee: float = Query(250.0, ge=0),
        gem_rate: float = Query(0.55, ge=0.0, le=1.0),
    ):
        conn = get_db()
        try:
            row = conn.execute("SELECT * FROM cards WHERE card_id = ?", (card_id,)).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="卡片不存在")

            keys = row.keys()
            raw_price = float(row["est_raw_price"] or 0) if "est_raw_price" in keys else 0.0
            psa10_price = float(row["psa10_price"] or 0) if "psa10_price" in keys else 0.0
            front_photo = row["front_photo"] if "front_photo" in keys else None
            back_photo = row["back_photo"] if "back_photo" in keys else None

            lab_res = _try_run_grading_lab(front_photo, back_photo)
            if lab_res is None:
                lab_res = {
                    "source": "fallback",
                    "overall_score": 8.5,
                    "centering_score": 8.5,
                    "corners_score": 8.5,
                    "edges_score": 8.5,
                    "surface_score": 8.5,
                    "psa_est": 8,
                    "bgs_est": 8.5,
                    "tag_est": 8,
                }

            roi = compute_grading_roi(
                raw_price=raw_price,
                psa10_price=psa10_price,
                grading_fee=grading_fee,
                gem_rate=gem_rate,
            )

            return {
                "status": "success",
                "card_id": card_id,
                "pregrade": lab_res,
                "roi": roi,
            }
        finally:
            conn.close()

    app.include_router(router)
    return {"status": "installed"}
