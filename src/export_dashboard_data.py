"""
将真实流量分析、A/B 实验统计检验与异动排查 Skill 结果打包为 app/data_bundle.js，
并附带神策风格埋点事件字典，支持双击 app/index.html 零部署离线交互。
"""

from __future__ import annotations

import json
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
REPORT_JSON = BASE_DIR / "outputs" / "traffic_diagnosis_report.json"
OUT_JS = BASE_DIR / "app" / "data_bundle.js"

SENSORS_SCHEMA = [
    {"event": "exposure", "cn": "商品/内容曝光", "trigger": "卡片可见面积≥50%且停留≥1秒", "props": "user_id, item_id, slot_id, exp_bucket, position, event_date", "metric_usage": "CTR / RPM / 长尾覆盖率 / 负反馈率分母"},
    {"event": "click", "cn": "商品/内容点击", "trigger": "用户点击推荐或搜索结果卡片进入商详", "props": "user_id, item_id, slot_id, exp_bucket, position, event_date", "metric_usage": "CTR 分子；点击加购率、点击下单率（CVR）分母"},
    {"event": "add_cart", "cn": "加入购物车", "trigger": "商详页或凑单区点击加购按钮成功", "props": "user_id, item_id, slot_id, exp_bucket, event_date", "metric_usage": "加购转化率分子，衡量商品匹配度与价格接受度"},
    {"event": "order", "cn": "提交并支付订单", "trigger": "归因窗口内完成订单支付（携带 gmv_cny）", "props": "user_id, item_id, slot_id, exp_bucket, gmv_cny", "metric_usage": "CVR / 曝光下单率 / ARPU / RPM 核心转化指标"},
    {"event": "dislike", "cn": "负反馈（不感兴趣）", "trigger": "用户点击推荐卡片右上角“不感兴趣/屏蔽”", "props": "user_id, item_id, slot_id, exp_bucket, position", "metric_usage": "生态健康度与策略发版故障熔断护栏指标（阈值 >3%）"},
]


def export_dashboard_bundle() -> dict:
    rep = json.loads(REPORT_JSON.read_text(encoding="utf-8"))
    bundle = {
        "meta": {
            "title": "推荐流量深挖与算法策略诊断平台（神策事件模型 + A/B 统计检验 + AI 诊断 Skill）",
            "date_range": "2026-03-01 ~ 2026-03-30",
        },
        "report": rep,
        "sensors_schema": SENSORS_SCHEMA,
    }
    payload = "window.__TRAFFIC_BUNDLE__ = " + json.dumps(bundle, ensure_ascii=False, indent=2) + ";\n"
    for target in (OUT_JS, BASE_DIR / "docs" / "data_bundle.js"):
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(payload, encoding="utf-8")
    return {"out_js": str(OUT_JS), "daily_points": len(rep["daily_trend"])}


if __name__ == "__main__":
    print(json.dumps(export_dashboard_bundle(), ensure_ascii=False, indent=2))
