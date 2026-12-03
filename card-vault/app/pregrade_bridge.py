# -*- coding: utf-8 -*-
"""AI 预评级与送评 ROI 测算桥接模块。

直接调用 grading-lab 原生管线（pipeline.analyze + ReportRenderer），
在同一次命名空间上下文中完成分析与渲染（确保 Enum 一致），并结合三级 PSA 10 查价计算送评 ROI。
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import logging
import os
import re
import sys
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger("pregrade_bridge")


def compute_grading_roi(
    raw_price: float,
    psa10_price: float,
    grading_fee: float = 250.0,
    gem_rate: float = 0.55,
    price_source: str = "",
) -> Dict[str, Any]:
    """计算送评经济账（支持任意同币种）。"""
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
            "price_source": price_source,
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
        "price_source": price_source,
    }


def _gemini_search_psa10_rmb(
    year_set: str, player: str, card_type: str, serial: str, raw_price: float
) -> Tuple[float, str]:
    """L2.5: 使用 gemini-flash-latest + google_search 联网查海外 PSA 10 实盘价，带 groundingChunks > 0 硬校验。"""
    import json
    import urllib.request

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key or not player or not year_set:
        return 0.0, ""
    base_url = os.environ.get("CARD_VISION_BASE_URL", "https://generativelanguage.googleapis.com").rstrip("/")
    model = os.environ.get("CARD_SEARCH_MODEL", "gemini-flash-latest").strip() or "gemini-flash-latest"
    fx_rate = float(os.environ.get("CARD_USD_CNY_RATE", "6.7") or 6.7)

    p_en = player.split("(")[-1].rstrip(")").strip() if "(" in player else player
    q_desc = f"{year_set} {p_en} {card_type} {serial} PSA 10".strip()
    prompt = (
        f"Search recent sold prices for trading card: {q_desc} on eBay, 130point, or PSA Price Guide. "
        'Reply ONLY with 1 compact JSON object: {"psa10_usd": number, "source": "eBay/130point/PSA"}'
    )
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "tools": [{"google_search": {}}],
        "generationConfig": {"temperature": 0.1, "maxOutputTokens": 256},
    }
    url = f"{base_url}/v1beta/models/{model}:generateContent"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json", "X-goog-api-key": api_key},
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        cand = (data.get("candidates") or [{}])[0]
        gm = cand.get("groundingMetadata") or {}
        chunks = gm.get("groundingChunks") or []
        if not chunks:
            return 0.0, ""
        parts = ((cand.get("content") or {}).get("parts") or [])
        text = "".join(str(p.get("text") or "") for p in parts).strip()
        m = re.search(r"\{[^{}]*\}", text, re.S)
        if not m:
            return 0.0, ""
        parsed = json.loads(m.group(0))
        usd = float(parsed.get("psa10_usd") or 0)
        if usd <= 0:
            return 0.0, ""
        rmb = round(usd * fx_rate, 2)
        if raw_price > 0 and not (raw_price * 0.8 <= rmb <= raw_price * 20.0):
            return 0.0, ""
        src = str(parsed.get("source") or "Google Search").strip()[:30]
        return rmb, f"Gemini 联网实盘 PSA 10（${usd:g} · {src}）"
    except Exception as exc:
        logger.debug("Gemini 联网 PSA 10 查价跳过：%s", exc)
        return 0.0, ""


def _default_psa_fee_rmb(raw_price: float, psa10_price: float) -> float:
    """按 PSA 申报价值分档计算合理评级费（人民币）。"""
    ref = max(float(raw_price or 0), float(psa10_price or 0))
    if ref <= 3500:
        return 250.0
    if ref <= 10000:
        return 450.0
    if ref <= 25000:
        return 900.0
    return 1800.0


def _resolve_psa10_price(conn, row, ns: Dict[str, Any]) -> Tuple[float, str]:
    """四级自动获取 PSA 10 参考价：L1 本地实盘 -> L2 scrapling -> L2.5 Gemini 联网 -> L3 行业保守倍率估算。"""
    keys = row.keys()
    raw_price = float(row["est_raw_price"] or 0) if "est_raw_price" in keys else 0.0
    stored_p10 = float(row["psa10_price"] or 0) if "psa10_price" in keys else 0.0
    if stored_p10 > 0:
        return stored_p10, "卡片已存 PSA 10 参考价"

    card_id = row["card_id"] if "card_id" in keys else ""
    player = str(row["player"] or "") if "player" in keys else ""
    year_set = str(row["year_set"] or "") if "year_set" in keys else ""
    serial = str(row["serial"] or "") if "serial" in keys else ""
    is_auto = bool(row["is_auto"]) if "is_auto" in keys else False

    # L1: 查本地 market_sales 严格同款(anchor_ok=1) PSA 10 实盘成交，且必须高于裸卡估值
    try:
        r = conn.execute(
            "SELECT price, sold_date FROM market_sales "
            "WHERE card_id = ? AND anchor_ok = 1 AND price > 0 "
            "AND (UPPER(title) LIKE '%PSA 10%' OR UPPER(title) LIKE '%PSA10%') "
            "ORDER BY sold_date DESC LIMIT 1",
            (card_id,),
        ).fetchone()
        if r and float(r["price"] or 0) > max(0.0, raw_price):
            return round(float(r["price"]), 2), f"本地实盘 PSA 10（{r['sold_date'] or '近期'}）"
    except Exception:
        pass

    # L2: 尝试调用现成 scrapling 服务实时查一次 PSA 10 成交（不阻塞主流程，超时 6s）
    scrapling_post = ns.get("_scrapling_post")
    if callable(scrapling_post) and player and year_set:
        try:
            q = f"{year_set} {player.split('(')[0].strip()} PSA 10".strip()
            one, _ = scrapling_post("/api/card/valuation", {"keyword": q, "max_history": 15}, timeout=6)
            if one and one.get("status") == "success":
                for sale in (one.get("recent_sales") or []):
                    title = str(sale.get("title") or "").upper()
                    price = float(sale.get("price") or 0)
                    if price > 0 and ("PSA 10" in title or "PSA10" in title):
                        return round(price, 2), "实时二级市场 PSA 10 成交"
        except Exception as exc:
            logger.debug("scrapling PSA 10 查价跳过：%s", exc)

    # L2.5: Gemini Paid 联网搜索海外 PSA 10 实盘（带 groundingChunks > 0 防幻觉校验）
    card_type = str(row["card_type"] or "") if "card_type" in keys else ""
    g_rmb, g_src = _gemini_search_psa10_rmb(year_set, player, card_type, serial, raw_price)
    if g_rmb > 0:
        return g_rmb, g_src

    # L3: 行业保守倍率兜底（明确标注为估算，支持报告页随时手动微调）
    if raw_price > 0:
        is_low_serial = bool(re.search(r"/\s*([1-9]|[1-4]\d|50)\b", serial))
        mult = 1.8 if (is_auto or is_low_serial) else 2.5
        return round(raw_price * mult, 2), f"行业倍率估算（裸卡 ×{mult}，可在下方手动修改）"

    return 0.0, ""


def _ensure_grading_lab_path() -> Optional[str]:
    for cand in (
        os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "grading-lab")),
        "/grading-lab",
    ):
        if os.path.isdir(cand):
            if cand not in sys.path:
                sys.path.insert(0, cand)
            return cand
    return None


@contextlib.contextmanager
def _grading_lab_env():
    """在 with 块期间隔离加载 grading-lab 的 app 包，退出时恢复 card-vault 的 app 包。"""
    import importlib
    import importlib.util

    lab_root = _ensure_grading_lab_path()
    if lab_root is None:
        yield None, None
        return
    saved_app = sys.modules.get("app")
    saved_sub = {k: v for k, v in sys.modules.items() if k.startswith("app.")}
    try:
        for k in list(saved_sub.keys()):
            sys.modules.pop(k, None)
        sys.modules.pop("app", None)
        if lab_root in sys.path:
            sys.path.remove(lab_root)
        sys.path.insert(0, lab_root)
        importlib.invalidate_caches()

        init_py = os.path.join(lab_root, "app", "__init__.py")
        spec = importlib.util.spec_from_file_location(
            "app", init_py, submodule_search_locations=[os.path.join(lab_root, "app")]
        )
        lab_pkg = importlib.util.module_from_spec(spec)
        sys.modules["app"] = lab_pkg
        if spec and spec.loader:
            spec.loader.exec_module(lab_pkg)

        lab_pipeline = importlib.import_module("app.pipeline")
        lab_render = importlib.import_module("app.report_render")
        yield lab_pipeline, lab_render
    finally:
        for k in [k for k in sys.modules if k == "app" or k.startswith("app.")]:
            sys.modules.pop(k, None)
        if saved_app is not None:
            sys.modules["app"] = saved_app
        sys.modules.update(saved_sub)


def _run_grading_lab_full(
    front_path: Optional[str],
    back_path: Optional[str],
    card_name: str = "Card",
    calibrated_centering: Optional[float] = None,
    lr_left: Optional[float] = None,
    tb_top: Optional[float] = None,
    render_html: bool = False,
) -> Optional[Dict[str, Any]]:
    """在同一次隔离上下文中运行 pipeline.analyze()（及可选 ReportRenderer），确保 Enum 100% 一致。"""
    if not front_path or not os.path.exists(front_path):
        return None
    try:
        import cv2

        front_img = cv2.imread(front_path)
        if front_img is None:
            return None
        back_img = cv2.imread(back_path) if (back_path and os.path.exists(back_path)) else None

        centering_override = None
        if lr_left is not None and tb_top is not None:
            l_pct = round(max(1.0, min(99.0, float(lr_left))), 1)
            r_pct = round(100.0 - l_pct, 1)
            t_pct = round(max(1.0, min(99.0, float(tb_top))), 1)
            b_pct = round(100.0 - t_pct, 1)
            centering_override = {
                "lr_ratio": f"{l_pct:g}/{r_pct:g}",
                "tb_ratio": f"{t_pct:g}/{b_pct:g}",
                "lr_worst": max(l_pct, r_pct),
                "tb_worst": max(t_pct, b_pct),
            }
        elif calibrated_centering is not None:
            worst = 50.0 if calibrated_centering >= 9.8 else (56.0 if calibrated_centering >= 9.0 else 62.0)
            other = round(100.0 - worst, 1)
            centering_override = {
                "lr_ratio": f"{worst:g}/{other:g}",
                "tb_ratio": f"{worst:g}/{other:g}",
                "lr_worst": worst,
                "tb_worst": worst,
            }

        with _grading_lab_env() as (lab_pipeline, lab_render):
            if lab_pipeline is None:
                return None
            res = lab_pipeline.analyze(
                front_img,
                back_img,
                card_name=card_name,
                centering_override=centering_override,
                make_evidence=True,
                vision=True,
            )
            rpt = res.report

            def _dim_val(name: str, default: float = 10.0) -> float:
                d = rpt.dimension(name)
                return round(float(d.subgrade), 2) if d is not None else default

            preds = dict(rpt.predictions or {})
            html_out = None
            if render_html and lab_render is not None:
                imgs = {}
                if getattr(res, "front_aligned", None) is not None:
                    imgs["card"] = lab_render._data_uri(res.front_aligned)
                for k, v in (getattr(res, "evidence", None) or {}).items():
                    imgs[k] = lab_render._data_uri(v) if hasattr(v, "shape") else v
                html_out = lab_render.ReportRenderer().render_html(rpt, images=imgs)

            return {
                "html": html_out,
                "summary": {
                    "source": "grading_lab",
                    "overall_score": round(float(rpt.overall), 2),
                    "centering_score": _dim_val("centering"),
                    "corners_score": _dim_val("corners"),
                    "edges_score": _dim_val("edges"),
                    "surface_score": _dim_val("surface"),
                    "psa_est": preds.get("PSA", round(float(rpt.overall))),
                    "bgs_est": preds.get("BGS", round(float(rpt.overall), 1)),
                    "tag_est": preds.get("CGC", round(float(rpt.overall))),
                    "signals_count": len(rpt.signals or []),
                    "zones_inspected": len(res.vision.zones_inspected) if res.vision else 0,
                },
            }
    except Exception as exc:
        logger.warning("grading-lab 管线调用失败，降级返回：%s", exc)
        return None


def _try_run_grading_lab(front_path: Optional[str], back_path: Optional[str]) -> Optional[Dict[str, Any]]:
    """兼容单元测试入口。"""
    full = _run_grading_lab_full(front_path, back_path)
    return full["summary"] if full is not None else None


def _inject_roi_and_print_bar(html: str, roi: Dict[str, Any]) -> str:
    """在 ReportRenderer 生成的专业报告中注入交互式送评 ROI 面板与打印 PDF 按钮。"""
    raw = float(roi.get("raw_price") or 0)
    p10 = float(roi.get("psa10_price") or 0)
    fee = float(roi.get("grading_fee") or 250)
    rate = round(float(roi.get("gem_rate") or 0.55) * 100)
    src_note = roi.get("price_source") or "可自由修改下方价格实时重算"

    roi_section = f"""
<style>
  .cv-print-bar {{ position:fixed; top:14px; right:18px; z-index:999; display:flex; gap:8px; }}
  .cv-print-btn {{ background:#10b981; color:#052e16; border:none; padding:9px 16px; border-radius:8px; font-weight:700; cursor:pointer; font-size:13px; box-shadow:0 6px 20px rgba(16,185,129,.35); }}
  .cv-roi-card {{ max-width:860px; margin:20px auto 40px; background:#0d111a; border:1px solid #1e293b; border-radius:14px; padding:20px 24px; color:#e2e8f0; font-family:-apple-system,BlinkMacSystemFont,'Noto Sans SC',sans-serif; }}
  .cv-roi-grid {{ display:grid; grid-template-columns:repeat(3,1fr); gap:12px; margin:14px 0; }}
  .cv-roi-grid label {{ display:block; font-size:11px; color:#94a3b8; margin-bottom:4px; }}
  .cv-roi-grid input {{ width:100%; background:#111827; border:1px solid #334155; color:#f8fafc; padding:7px 10px; border-radius:8px; font-size:14px; }}
  .cv-roi-res {{ display:grid; grid-template-columns:repeat(4,1fr); gap:10px; margin-top:12px; background:#111827; padding:12px; border-radius:10px; }}
  .cv-roi-res div span {{ display:block; font-size:11px; color:#94a3b8; }}
  .cv-roi-res div b {{ font-size:15px; color:#34d399; }}
  @media print {{ .no-print {{ display:none !important; }} body {{ -webkit-print-color-adjust:exact; print-color-adjust:exact; }} }}
</style>
<div class="cv-print-bar no-print">
  <button class="cv-print-btn" onclick="window.print()">🖨️ 打印 / 导出 PDF</button>
</div>
<section class="cv-roi-card">
  <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:6px">
    <h3 style="margin:0;font-size:15px;color:#34d399">💰 送评 ROI 经济账（支持实时调参）</h3>
    <span style="font-size:11px;color:#94a3b8">PSA 10 价格来源：{src_note}</span>
  </div>
  <div class="cv-roi-grid">
    <div><label>裸卡估值 (¥)</label><input id="roi-raw" type="number" value="{raw}" oninput="recalcRoi()"></div>
    <div><label>PSA 10 参考价 (¥)</label><input id="roi-p10" type="number" value="{p10}" oninput="recalcRoi()"></div>
    <div><label>评级费 (¥)</label><input id="roi-fee" type="number" value="{fee}" oninput="recalcRoi()"></div>
  </div>
  <div class="no-print" style="margin:8px 0">
    <label style="font-size:12px;color:#94a3b8">我的出 10 把握：<b id="roi-rate-lbl">{rate}%</b></label>
    <input id="roi-rate" type="range" min="0" max="100" value="{rate}" style="width:100%" oninput="recalcRoi()">
  </div>
  <div class="cv-roi-res" id="roi-out"></div>
</section>
<script>
function recalcRoi() {{
  const raw = parseFloat(document.getElementById('roi-raw').value) || 0;
  const p10 = parseFloat(document.getElementById('roi-p10').value) || 0;
  const fee = parseFloat(document.getElementById('roi-fee').value) || 0;
  const rate = (parseFloat(document.getElementById('roi-rate').value) || 0) / 100;
  document.getElementById('roi-rate-lbl').textContent = Math.round(rate * 100) + '%';
  const out = document.getElementById('roi-out');
  if (raw <= 0 || p10 <= 0) {{
    out.innerHTML = '<div style="grid-column:span 4;color:#94a3b8;font-size:13px">请输入裸卡与 PSA 10 参考价即可实时测算送评 ROI</div>';
    return;
  }}
  const mult = (p10 / raw).toFixed(2);
  const net10 = (p10 - raw - fee).toFixed(0);
  const ev = (rate * (p10 - raw - fee) + (1 - rate) * (-fee)).toFixed(0);
  const verdict = (ev > 0 && net10 > 0) ? '✅ 值得送评' : '⚠️ 谨慎/不建议';
  out.innerHTML = `<div><span>决策</span><b>${{verdict}}</b></div><div><span>10分倍数</span><b>${{mult}}x</b></div><div><span>评到10净赚</span><b>¥${{net10}}</b></div><div><span>期望收益(EV)</span><b>¥${{ev}}</b></div>`;
}}
recalcRoi();
</script>
"""
    if "</body>" in html:
        return html.replace("</body>", roi_section + "\n</body>")
    return html + roi_section


def attach(ns: Dict[str, Any]) -> Dict[str, Any]:
    """将 /api/cards/{card_id}/pregrade、/report 与 /leaderboard 路由挂载到 FastAPI app。"""
    app = ns.get("app")
    get_db = ns.get("get_db")
    if app is None or get_db is None:
        return {"status": "skipped", "reason": "missing app or get_db"}

    existing = {getattr(r, "path", "") for r in app.routes}
    if "/api/cards/{card_id}/pregrade" in existing:
        return {"status": "already"}

    from fastapi import APIRouter, HTTPException, Query
    from fastapi.responses import HTMLResponse

    router = APIRouter()

    @router.post("/api/cards/{card_id}/pregrade")
    def pregrade_card(
        card_id: str,
        grading_fee: float = Query(250.0, ge=0),
        gem_rate: float = Query(0.55, ge=0.0, le=1.0),
        calibrated_centering: Optional[float] = Query(None, ge=0.0, le=10.0),
        lr_left: Optional[float] = Query(None, ge=1.0, le=99.0),
        tb_top: Optional[float] = Query(None, ge=1.0, le=99.0),
    ):
        conn = get_db()
        try:
            row = conn.execute("SELECT * FROM cards WHERE card_id = ?", (card_id,)).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="卡片不存在")

            keys = row.keys()
            raw_price = float(row["est_raw_price"] or 0) if "est_raw_price" in keys else 0.0
            psa10_price, price_source = _resolve_psa10_price(conn, row, ns)
            player = row["player"] if "player" in keys else card_id
            year_set = row["year_set"] if "year_set" in keys else ""
            card_name = f"{player} · {year_set}".strip(" ·")

            f_name = row["img_front"] if "img_front" in keys else None
            front_photo = os.path.join("/app/uploads", f_name) if f_name else None
            b_name = row["img_back"] if "img_back" in keys else None
            back_photo = os.path.join("/app/uploads", b_name) if b_name else None

            full = _run_grading_lab_full(
                front_photo,
                back_photo,
                card_name=card_name,
                calibrated_centering=calibrated_centering,
                lr_left=lr_left,
                tb_top=tb_top,
                render_html=False,
            )
            if full is not None:
                lab_res = full["summary"]
            else:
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

            eff_fee = _default_psa_fee_rmb(raw_price, psa10_price) if grading_fee == 250.0 else grading_fee
            roi = compute_grading_roi(
                raw_price=raw_price,
                psa10_price=psa10_price,
                grading_fee=eff_fee,
                gem_rate=gem_rate,
                price_source=price_source,
            )

            conn.execute(
                "CREATE TABLE IF NOT EXISTS pregrade_results ("
                "card_id TEXT PRIMARY KEY, source TEXT, overall_score REAL, "
                "centering_score REAL, corners_score REAL, edges_score REAL, surface_score REAL, "
                "psa_est REAL, bgs_est REAL, tag_est REAL, updated_at TEXT)"
            )
            conn.execute(
                "INSERT OR REPLACE INTO pregrade_results "
                "(card_id, source, overall_score, centering_score, corners_score, edges_score, surface_score, psa_est, bgs_est, tag_est, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    card_id,
                    lab_res.get("source", "fallback"),
                    lab_res.get("overall_score", 8.5),
                    lab_res.get("centering_score", 8.5),
                    lab_res.get("corners_score", 8.5),
                    lab_res.get("edges_score", 8.5),
                    lab_res.get("surface_score", 8.5),
                    lab_res.get("psa_est", 8),
                    lab_res.get("bgs_est", 8.5),
                    lab_res.get("tag_est", 8),
                    _dt.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"),
                ),
            )
            conn.commit()

            return {
                "status": "success",
                "card_id": card_id,
                "pregrade": lab_res,
                "roi": roi,
            }
        finally:
            conn.close()

    @router.get("/api/cards/{card_id}/pregrade/report", response_class=HTMLResponse)
    def pregrade_report_html(
        card_id: str,
        grading_fee: float = Query(250.0, ge=0),
        gem_rate: float = Query(0.55, ge=0.0, le=1.0),
        calibrated_centering: Optional[float] = Query(None, ge=0.0, le=10.0),
        lr_left: Optional[float] = Query(None, ge=1.0, le=99.0),
        tb_top: Optional[float] = Query(None, ge=1.0, le=99.0),
    ):
        conn = get_db()
        try:
            row = conn.execute("SELECT * FROM cards WHERE card_id = ?", (card_id,)).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="卡片不存在")
            keys = row.keys()
            raw_price = float(row["est_raw_price"] or 0) if "est_raw_price" in keys else 0.0
            psa10_price, price_source = _resolve_psa10_price(conn, row, ns)
            player = row["player"] if "player" in keys else card_id
            year_set = row["year_set"] if "year_set" in keys else ""
            card_name = f"{player} · {year_set}".strip(" ·")
            f_name = row["img_front"] if "img_front" in keys else None
            front_photo = os.path.join("/app/uploads", f_name) if f_name else None
            b_name = row["img_back"] if "img_back" in keys else None
            back_photo = os.path.join("/app/uploads", b_name) if b_name else None
        finally:
            conn.close()

        eff_fee = _default_psa_fee_rmb(raw_price, psa10_price) if grading_fee == 250.0 else grading_fee
        roi = compute_grading_roi(raw_price, psa10_price, eff_fee, gem_rate, price_source=price_source)
        full = _run_grading_lab_full(
            front_photo,
            back_photo,
            card_name=card_name,
            calibrated_centering=calibrated_centering,
            lr_left=lr_left,
            tb_top=tb_top,
            render_html=True,
        )
        if full is not None and full.get("html"):
            return HTMLResponse(content=_inject_roi_and_print_bar(full["html"], roi))

        return HTMLResponse(content="<html><body><h3>未找到卡片正面照片，无法生成报告</h3></body></html>", status_code=400)

    @router.get("/api/pregrade/leaderboard")
    def pregrade_leaderboard(limit: int = Query(20, ge=1, le=200)):
        conn = get_db()
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS pregrade_results ("
                "card_id TEXT PRIMARY KEY, source TEXT, overall_score REAL, "
                "centering_score REAL, corners_score REAL, edges_score REAL, surface_score REAL, "
                "psa_est REAL, bgs_est REAL, tag_est REAL, updated_at TEXT)"
            )
            rows = conn.execute(
                "SELECT p.*, c.player, c.year_set, c.card_type, c.serial, c.status "
                "FROM pregrade_results p LEFT JOIN cards c ON p.card_id = c.card_id "
                "ORDER BY p.overall_score DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return {"status": "success", "count": len(rows), "items": [dict(r) for r in rows]}
        finally:
            conn.close()

    app.include_router(router)
    return {"status": "installed"}
