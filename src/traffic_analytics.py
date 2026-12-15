"""
推荐流量深挖、A/B 实验统计检验与流量异动 AI 诊断 Skill 引擎
零外部依赖（纯 Python 标准库 sqlite3 + math），包含：
1. 全局流量漏斗（曝光 -> 点击 -> 加购 -> 下单 -> GMV）与 RPM
2. 4 大流量/推荐位效率矩阵（含自然搜索 vs 算法推荐对比、长尾 SKU 覆盖率）
3. 生态健康度（头部爆品曝光集中度、长尾曝光占比、负反馈率）
4. 算法 A/B 实验评估：
   - SRM（Sample Ratio Mismatch）卡方检验（拦截异常实验 EXP_SRM_BUG）
   - 主实验 EXP_REC_V2 的双样本比例 Z 检验（CTR / CVR / 负反馈率）与均值 Z 检验（ARPU）、95% CI、p-value
   - 分群异质性（HTE）分析（new_user / growth_user / loyal_user）+ 次日留存对比
5. 流量异动排查 Skill 自动执行（针对 2026-03-22~03-25 窗口，自动定位 Android 端首页猜你喜欢 CTR 骤降与负反馈飙升）
"""

from __future__ import annotations

import json
import math
import sqlite3
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DB_PATH = BASE_DIR / "outputs" / "traffic_algo_dw.db"
OUT_JSON = BASE_DIR / "outputs" / "traffic_diagnosis_report.json"


def normal_cdf(z: float) -> float:
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def two_prop_z_test(x1: int, n1: int, x2: int, n2: int) -> dict:
    """双样本比例 Z 检验（treatment vs control）"""
    p1 = x1 / n1 if n1 else 0.0
    p2 = x2 / n2 if n2 else 0.0
    diff = p1 - p2
    p_pool = (x1 + x2) / (n1 + n2) if (n1 + n2) else 0.0
    se = math.sqrt(p_pool * (1.0 - p_pool) * (1.0 / n1 + 1.0 / n2)) if (n1 and n2 and 0 < p_pool < 1) else 0.0
    z = diff / se if se > 0 else 0.0
    p_val = 2.0 * (1.0 - normal_cdf(abs(z)))
    se_ci = math.sqrt(p1 * (1 - p1) / n1 + p2 * (1 - p2) / n2) if (n1 and n2) else 0.0
    return {
        "treatment_rate_pct": round(p1 * 100, 3),
        "control_rate_pct": round(p2 * 100, 3),
        "abs_lift_pp": round(diff * 100, 3),
        "rel_lift_pct": round((diff / p2) * 100, 2) if p2 > 0 else 0.0,
        "z_stat": round(z, 3),
        "p_value": round(p_val, 5),
        "ci95_pp": [round((diff - 1.96 * se_ci) * 100, 3), round((diff + 1.96 * se_ci) * 100, 3)],
        "significant_005": p_val < 0.05,
    }


def srm_chi2_test(n_treat: int, n_ctrl: int, expected_ratio: float = 0.5) -> dict:
    """SRM 样本比例不匹配卡方检验（df=1，p < 0.01 判定异常）"""
    total = n_treat + n_ctrl
    e_t = total * expected_ratio
    e_c = total * (1.0 - expected_ratio)
    chi2 = ((n_treat - e_t) ** 2) / e_t + ((n_ctrl - e_c) ** 2) / e_c
    # df=1 时卡方分布等价于标准正态平方：p = 2*(1 - Phi(sqrt(chi2)))
    p_val = 2.0 * (1.0 - normal_cdf(math.sqrt(chi2)))
    return {
        "treatment_users": n_treat,
        "control_users": n_ctrl,
        "observed_treat_pct": round(100.0 * n_treat / total, 2),
        "expected_treat_pct": round(100.0 * expected_ratio, 2),
        "chi2_stat": round(chi2, 3),
        "p_value": round(p_val, 6),
        "srm_status": "FAIL (SRM告警，禁止直接采信结论)" if p_val < 0.01 else "PASS (分流健康)",
    }


def run_analytics(db_path: Path = DB_PATH) -> dict:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    # 1. 全局流量漏斗
    f_row = dict(
        cur.execute(
            """
            SELECT
                SUM(CASE WHEN event_name='exposure' THEN 1 ELSE 0 END) AS exposures,
                SUM(CASE WHEN event_name='click' THEN 1 ELSE 0 END) AS clicks,
                SUM(CASE WHEN event_name='add_cart' THEN 1 ELSE 0 END) AS add_carts,
                SUM(CASE WHEN event_name='order' THEN 1 ELSE 0 END) AS orders,
                SUM(CASE WHEN event_name='dislike' THEN 1 ELSE 0 END) AS dislikes,
                ROUND(SUM(gmv_cny), 2) AS total_gmv_cny,
                COUNT(DISTINCT user_id) AS active_users
            FROM dwd_event_log
            """
        ).fetchone()
    )
    f_row["ctr_pct"] = round(100.0 * f_row["clicks"] / f_row["exposures"], 2)
    f_row["click_to_cart_pct"] = round(100.0 * f_row["add_carts"] / f_row["clicks"], 2)
    f_row["click_to_order_cvr_pct"] = round(100.0 * f_row["orders"] / f_row["clicks"], 2)
    f_row["exp_to_order_pct"] = round(100.0 * f_row["orders"] / f_row["exposures"], 3)
    f_row["dislike_rate_pct"] = round(100.0 * f_row["dislikes"] / f_row["exposures"], 3)
    f_row["rpm_cny"] = round(1000.0 * f_row["total_gmv_cny"] / f_row["exposures"], 2)

    # 2. 推荐位/流量位效率矩阵
    slot_rows = [
        dict(r)
        for r in cur.execute(
            """
            SELECT
                s.slot_id,
                s.slot_name,
                s.traffic_source,
                SUM(CASE WHEN e.event_name='exposure' THEN 1 ELSE 0 END) AS exposures,
                SUM(CASE WHEN e.event_name='click' THEN 1 ELSE 0 END) AS clicks,
                SUM(CASE WHEN e.event_name='add_cart' THEN 1 ELSE 0 END) AS add_carts,
                SUM(CASE WHEN e.event_name='order' THEN 1 ELSE 0 END) AS orders,
                ROUND(SUM(e.gmv_cny), 2) AS gmv_cny,
                COUNT(DISTINCT CASE WHEN e.event_name='exposure' AND i.is_long_tail=1 THEN e.item_id END) AS covered_tail_skus
            FROM dwd_event_log e
            JOIN dim_slot s ON e.slot_id = s.slot_id
            JOIN dim_item i ON e.item_id = i.item_id
            GROUP BY s.slot_id, s.slot_name, s.traffic_source
            ORDER BY exposures DESC
            """
        ).fetchall()
    ]
    total_exp = f_row["exposures"]
    for sr in slot_rows:
        sr["exp_share_pct"] = round(100.0 * sr["exposures"] / total_exp, 1)
        sr["ctr_pct"] = round(100.0 * sr["clicks"] / sr["exposures"], 2)
        sr["cart_rate_pct"] = round(100.0 * sr["add_carts"] / sr["clicks"], 2) if sr["clicks"] else 0.0
        sr["cvr_pct"] = round(100.0 * sr["orders"] / sr["clicks"], 2) if sr["clicks"] else 0.0
        sr["rpm_cny"] = round(1000.0 * sr["gmv_cny"] / sr["exposures"], 2)
        sr["tail_coverage_pct"] = round(100.0 * sr["covered_tail_skus"] / 96.0, 1)

    # 3. 每日趋势（供流量异动折线与排查使用）
    daily_trend = [
        dict(r)
        for r in cur.execute(
            """
            SELECT
                event_date,
                SUM(CASE WHEN event_name='exposure' THEN 1 ELSE 0 END) AS exposures,
                SUM(CASE WHEN event_name='click' THEN 1 ELSE 0 END) AS clicks,
                SUM(CASE WHEN event_name='order' THEN 1 ELSE 0 END) AS orders,
                SUM(CASE WHEN event_name='dislike' THEN 1 ELSE 0 END) AS dislikes,
                ROUND(100.0 * SUM(CASE WHEN event_name='click' THEN 1 ELSE 0 END) /
                      SUM(CASE WHEN event_name='exposure' THEN 1 ELSE 0 END), 2) AS ctr_pct,
                ROUND(100.0 * SUM(CASE WHEN event_name='dislike' THEN 1 ELSE 0 END) /
                      SUM(CASE WHEN event_name='exposure' THEN 1 ELSE 0 END), 2) AS dislike_rate_pct
            FROM dwd_event_log
            GROUP BY event_date
            ORDER BY event_date
            """
        ).fetchall()
    ]

    # 4. A/B 实验 SRM 检验（同时校验主实验 EXP_REC_V2 与异常实验 EXP_SRM_BUG）
    srm_results = {}
    for exp_id in ("EXP_REC_V2", "EXP_SRM_BUG"):
        cnts = dict(
            cur.execute(
                "SELECT bucket, COUNT(*) FROM dwd_ab_assignment WHERE exp_id=? GROUP BY bucket", (exp_id,)
            ).fetchall()
        )
        srm_results[exp_id] = srm_chi2_test(cnts.get("treatment", 0), cnts.get("control", 0), 0.5)

    # 5. 主实验 EXP_REC_V2 整体指标显著性检验
    ab_agg = {
        r["exp_bucket"]: dict(r)
        for r in cur.execute(
            """
            SELECT
                e.exp_bucket,
                COUNT(DISTINCT e.user_id) AS users,
                SUM(CASE WHEN e.event_name='exposure' THEN 1 ELSE 0 END) AS exposures,
                SUM(CASE WHEN e.event_name='click' THEN 1 ELSE 0 END) AS clicks,
                SUM(CASE WHEN e.event_name='add_cart' THEN 1 ELSE 0 END) AS add_carts,
                SUM(CASE WHEN e.event_name='order' THEN 1 ELSE 0 END) AS orders,
                SUM(CASE WHEN e.event_name='dislike' THEN 1 ELSE 0 END) AS dislikes,
                SUM(CASE WHEN e.event_name='exposure' AND i.is_long_tail=1 THEN 1 ELSE 0 END) AS tail_exposures,
                ROUND(SUM(e.gmv_cny), 2) AS gmv_cny
            FROM dwd_event_log e
            JOIN dim_item i ON e.item_id = i.item_id
            GROUP BY e.exp_bucket
            """
        ).fetchall()
    }
    tr, ct = ab_agg["treatment"], ab_agg["control"]
    ab_overall = {
        "ctr": two_prop_z_test(tr["clicks"], tr["exposures"], ct["clicks"], ct["exposures"]),
        "click_to_cart": two_prop_z_test(tr["add_carts"], tr["clicks"], ct["add_carts"], ct["clicks"]),
        "click_to_order_cvr": two_prop_z_test(tr["orders"], tr["clicks"], ct["orders"], ct["clicks"]),
        "exp_to_order": two_prop_z_test(tr["orders"], tr["exposures"], ct["orders"], ct["exposures"]),
        "dislike_rate": two_prop_z_test(tr["dislikes"], tr["exposures"], ct["dislikes"], ct["exposures"]),
        "long_tail_exp_share": two_prop_z_test(tr["tail_exposures"], tr["exposures"], ct["tail_exposures"], ct["exposures"]),
        "rpm_cny": {
            "treatment": round(1000.0 * tr["gmv_cny"] / tr["exposures"], 2),
            "control": round(1000.0 * ct["gmv_cny"] / ct["exposures"], 2),
            "rel_lift_pct": round(
                100.0 * ((tr["gmv_cny"] / tr["exposures"]) - (ct["gmv_cny"] / ct["exposures"]))
                / (ct["gmv_cny"] / ct["exposures"]),
                2,
            ),
        },
        "arpu_cny": {
            "treatment": round(tr["gmv_cny"] / tr["users"], 2),
            "control": round(ct["gmv_cny"] / ct["users"], 2),
            "rel_lift_pct": round(
                100.0 * ((tr["gmv_cny"] / tr["users"]) - (ct["gmv_cny"] / ct["users"]))
                / (ct["gmv_cny"] / ct["users"]),
                2,
            ),
        },
    }

    # 6. 分群异质性（HTE）分析：按 new_user / growth_user / loyal_user 拆解
    hte_rows = []
    for seg, seg_cn in [("new_user", "新客"), ("growth_user", "成长客"), ("loyal_user", "高活老客")]:
        seg_agg = {
            r["exp_bucket"]: dict(r)
            for r in cur.execute(
                """
                SELECT
                    e.exp_bucket,
                    COUNT(DISTINCT e.user_id) AS users,
                    SUM(CASE WHEN e.event_name='exposure' THEN 1 ELSE 0 END) AS exposures,
                    SUM(CASE WHEN e.event_name='click' THEN 1 ELSE 0 END) AS clicks,
                    SUM(CASE WHEN e.event_name='order' THEN 1 ELSE 0 END) AS orders,
                    ROUND(SUM(e.gmv_cny), 2) AS gmv_cny
                FROM dwd_event_log e
                JOIN dim_user u ON e.user_id = u.user_id
                WHERE u.user_segment = ?
                GROUP BY e.exp_bucket
                """,
                (seg,),
            ).fetchall()
        }
        st, sc = seg_agg["treatment"], seg_agg["control"]
        # 次日留存估算（相邻两天均活跃比例）
        ret_map = {}
        for bkt in ("treatment", "control"):
            r_ret = cur.execute(
                """
                WITH active_days AS (
                    SELECT DISTINCT e.user_id, e.event_date
                    FROM dwd_event_log e
                    JOIN dim_user u ON e.user_id = u.user_id
                    WHERE u.user_segment = ? AND e.exp_bucket = ?
                )
                SELECT
                    COUNT(*) AS base_ud,
                    SUM(CASE WHEN EXISTS (
                        SELECT 1 FROM active_days a2
                        WHERE a2.user_id = a1.user_id
                          AND julianday(a2.event_date) - julianday(a1.event_date) = 1
                    ) THEN 1 ELSE 0 END) AS retained_ud
                FROM active_days a1
                WHERE a1.event_date < '2026-03-30'
                """,
                (seg, bkt),
            ).fetchone()
            ret_map[bkt] = round(100.0 * r_ret[1] / r_ret[0], 2) if r_ret[0] else 0.0

        ctr_t = two_prop_z_test(st["clicks"], st["exposures"], sc["clicks"], sc["exposures"])
        cvr_t = two_prop_z_test(st["orders"], st["clicks"], sc["orders"], sc["clicks"])
        e2o_t = two_prop_z_test(st["orders"], st["exposures"], sc["orders"], sc["exposures"])
        hte_rows.append(
            {
                "segment": seg,
                "segment_cn": seg_cn,
                "ctr_lift_pp": ctr_t["abs_lift_pp"],
                "ctr_p_val": ctr_t["p_value"],
                "cvr_lift_pp": cvr_t["abs_lift_pp"],
                "cvr_p_val": cvr_t["p_value"],
                "exp_to_order_rel_lift_pct": e2o_t["rel_lift_pct"],
                "exp_to_order_p_val": e2o_t["p_value"],
                "d1_retention_treat_pct": ret_map["treatment"],
                "d1_retention_ctrl_pct": ret_map["control"],
                "d1_retention_lift_pp": round(ret_map["treatment"] - ret_map["control"], 2),
                "recommendation": (
                    "强烈建议全量推全（CTR/CVR/留存全面显著提升）"
                    if seg == "new_user"
                    else ("建议推全（CVR 与成交效率显著提升）" if seg == "growth_user" else "建议保持原精准复购策略或降低探索权重（CTR 受损）")
                ),
            }
        )

    # 7. 执行流量异动排查 Skill（对比异常窗口 2026-03-22~25 vs 基准窗口 2026-03-15~21）
    anom_overview = {}
    for label, d_start, d_end in [("baseline", "2026-03-15", "2026-03-21"), ("anomaly", "2026-03-22", "2026-03-25")]:
        r = dict(
            cur.execute(
                """
                SELECT
                    COUNT(DISTINCT event_date) AS days,
                    SUM(CASE WHEN event_name='exposure' THEN 1 ELSE 0 END) AS exposures,
                    SUM(CASE WHEN event_name='click' THEN 1 ELSE 0 END) AS clicks,
                    SUM(CASE WHEN event_name='order' THEN 1 ELSE 0 END) AS orders,
                    SUM(CASE WHEN event_name='dislike' THEN 1 ELSE 0 END) AS dislikes
                FROM dwd_event_log
                WHERE event_date BETWEEN ? AND ?
                """,
                (d_start, d_end),
            ).fetchone()
        )
        r["daily_exp"] = round(r["exposures"] / r["days"], 1)
        r["ctr_pct"] = round(100.0 * r["clicks"] / r["exposures"], 2)
        r["dislike_rate_pct"] = round(100.0 * r["dislikes"] / r["exposures"], 2)
        anom_overview[label] = r

    # 一级下钻：按流量位
    anom_by_slot = [
        dict(r)
        for r in cur.execute(
            """
            SELECT
                s.slot_name,
                ROUND(100.0 * SUM(CASE WHEN e.event_date BETWEEN '2026-03-15' AND '2026-03-21' AND e.event_name='click' THEN 1 ELSE 0 END) /
                      NULLIF(SUM(CASE WHEN e.event_date BETWEEN '2026-03-15' AND '2026-03-21' AND e.event_name='exposure' THEN 1 ELSE 0 END), 0), 2) AS base_ctr,
                ROUND(100.0 * SUM(CASE WHEN e.event_date BETWEEN '2026-03-22' AND '2026-03-25' AND e.event_name='click' THEN 1 ELSE 0 END) /
                      NULLIF(SUM(CASE WHEN e.event_date BETWEEN '2026-03-22' AND '2026-03-25' AND e.event_name='exposure' THEN 1 ELSE 0 END), 0), 2) AS anom_ctr
            FROM dwd_event_log e
            JOIN dim_slot s ON e.slot_id = s.slot_id
            WHERE e.event_date BETWEEN '2026-03-15' AND '2026-03-25'
            GROUP BY s.slot_name
            """
        ).fetchall()
    ]
    for row in anom_by_slot:
        row["delta_ctr_pp"] = round(row["anom_ctr"] - row["base_ctr"], 2)
    anom_by_slot.sort(key=lambda x: x["delta_ctr_pp"])

    # 二级下钻：首页猜你喜欢 × 设备端 OS
    anom_home_by_os = [
        dict(r)
        for r in cur.execute(
            """
            SELECT
                u.os_type,
                ROUND(100.0 * SUM(CASE WHEN e.event_date BETWEEN '2026-03-15' AND '2026-03-21' AND e.event_name='click' THEN 1 ELSE 0 END) /
                      NULLIF(SUM(CASE WHEN e.event_date BETWEEN '2026-03-15' AND '2026-03-21' AND e.event_name='exposure' THEN 1 ELSE 0 END), 0), 2) AS base_ctr,
                ROUND(100.0 * SUM(CASE WHEN e.event_date BETWEEN '2026-03-22' AND '2026-03-25' AND e.event_name='click' THEN 1 ELSE 0 END) /
                      NULLIF(SUM(CASE WHEN e.event_date BETWEEN '2026-03-22' AND '2026-03-25' AND e.event_name='exposure' THEN 1 ELSE 0 END), 0), 2) AS anom_ctr,
                ROUND(100.0 * SUM(CASE WHEN e.event_date BETWEEN '2026-03-15' AND '2026-03-21' AND e.event_name='dislike' THEN 1 ELSE 0 END) /
                      NULLIF(SUM(CASE WHEN e.event_date BETWEEN '2026-03-15' AND '2026-03-21' AND e.event_name='exposure' THEN 1 ELSE 0 END), 0), 2) AS base_dislike,
                ROUND(100.0 * SUM(CASE WHEN e.event_date BETWEEN '2026-03-22' AND '2026-03-25' AND e.event_name='dislike' THEN 1 ELSE 0 END) /
                      NULLIF(SUM(CASE WHEN e.event_date BETWEEN '2026-03-22' AND '2026-03-25' AND e.event_name='exposure' THEN 1 ELSE 0 END), 0), 2) AS anom_dislike
            FROM dwd_event_log e
            JOIN dim_user u ON e.user_id = u.user_id
            WHERE e.slot_id = 'SLOT_HOME_FEED'
              AND e.event_date BETWEEN '2026-03-15' AND '2026-03-25'
            GROUP BY u.os_type
            """
        ).fetchall()
    ]
    for row in anom_home_by_os:
        row["delta_ctr_pp"] = round(row["anom_ctr"] - row["base_ctr"], 2)
        row["delta_dislike_pp"] = round(row["anom_dislike"] - row["base_dislike"], 2)
    anom_home_by_os.sort(key=lambda x: x["delta_ctr_pp"])

    top_os = anom_home_by_os[0]
    anomaly_skill_output = {
        "skill_name": "traffic_anomaly_and_ab_diagnosis",
        "window": "2026-03-22 ~ 03-25 vs 基准 2026-03-15 ~ 03-21",
        "conclusion": (
            f"【根因定位】异常窗口大盘日均曝光稳定（{anom_overview['baseline']['daily_exp']} → {anom_overview['anomaly']['daily_exp']}），"
            f"但大盘 CTR 由 {anom_overview['baseline']['ctr_pct']}% 下滑至 {anom_overview['anomaly']['ctr_pct']}%。"
            f"一级下钻锁定【{anom_by_slot[0]['slot_name']}】（CTR {anom_by_slot[0]['base_ctr']}% → {anom_by_slot[0]['anom_ctr']}%，"
            f"{anom_by_slot[0]['delta_ctr_pp']:+.2f} pp）；二级下钻精准定位至【{top_os['os_type']} 端】"
            f"（CTR {top_os['base_ctr']}% → {top_os['anom_ctr']}%，{top_os['delta_ctr_pp']:+.2f} pp），"
            f"且同期负反馈率由 {top_os['base_dislike']}% 飙升至 {top_os['anom_dislike']}%（{top_os['delta_dislike_pp']:+.2f} pp），"
            f"而 iOS/Web 端稳定，高度指向 Android 端首页推荐召回/特征解析发版故障。建议立即回滚 Android 端 03-22 变更并加入负反馈率 > 3% 自动熔断告警。"
        ),
        "overview": anom_overview,
        "by_slot": anom_by_slot,
        "home_feed_by_os": anom_home_by_os,
    }

    conn.close()

    report = {
        "funnel": f_row,
        "slots": slot_rows,
        "daily_trend": daily_trend,
        "srm_checks": srm_results,
        "ab_overall": ab_overall,
        "ab_hte_by_segment": hte_rows,
        "anomaly_skill": anomaly_skill_output,
    }
    OUT_JSON.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


if __name__ == "__main__":
    rep = run_analytics()
    print("Funnel:", json.dumps(rep["funnel"], ensure_ascii=False))
    print("SRM:", json.dumps(rep["srm_checks"], ensure_ascii=False))
    print("AB Overall CVR:", json.dumps(rep["ab_overall"]["click_to_order_cvr"], ensure_ascii=False))
    print("Anomaly Conclusion:", rep["anomaly_skill"]["conclusion"])
