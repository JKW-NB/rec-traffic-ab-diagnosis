"""
构建贴近电商/内容推荐算法平台的神策风格（Sensors-style）埋点事件数仓（SQLite）
零外部依赖，确定性随机种子（seed=2026），完全可复现。

表结构遵循神策标准 Event + User + Item/Slot 模型：
1. dim_user: 用户画像表（新客/成长客/高活老客、设备端、城市等级、注册日期）
2. dim_item: 商品/内容池表（含头部爆品 vs 长尾新品，价格带、品类、冷启动标记）
3. dim_slot: 流量位/推荐位维表（首页猜你喜欢、商详相似推荐、搜索混排、购物车凑单）
4. dwd_ab_assignment: 算法实验分流表（包含正常 50/50 策略实验 + 1 个刻意植入的 SRM 异常实验）
5. dwd_event_log: 神策风格行为事件流水表（exposure -> click -> add_cart -> order / dislike）
   - 刻意植入 3 大真实算法业务现象供数据诊断：
     (a) 实验组 exp_v2_diversity：CTR 略降但 CVR/ARPU/长尾覆盖显著提升，且对新客增益最大（分群异质性）
     (b) 异常实验 exp_v3_srm_bug：分流比例 54.5:45.5，用于验证 SRM 卡方自动拦截
     (c) 2026-03-22~25 首页猜你喜欢在 Android 端 CTR 突降（模拟策略发版故障），供流量异动 Skill 自动定位
"""

from __future__ import annotations

import json
import random
import sqlite3
from datetime import date, timedelta
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
OUTPUT_DIR = BASE_DIR / "outputs"
DB_PATH = OUTPUT_DIR / "traffic_algo_dw.db"


def build_traffic_warehouse(db_path: Path = DB_PATH) -> dict:
    rng = random.Random(2026)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()

    conn = sqlite3.connect(str(db_path))
    cur = conn.cursor()

    cur.executescript(
        """
        CREATE TABLE dim_user (
            user_id TEXT PRIMARY KEY,
            user_segment TEXT NOT NULL,      -- new_user / growth_user / loyal_user
            os_type TEXT NOT NULL,           -- Android / iOS / Web
            city_tier TEXT NOT NULL,         -- T1 / T2 / T3+
            register_date TEXT NOT NULL
        );

        CREATE TABLE dim_item (
            item_id TEXT PRIMARY KEY,
            item_name TEXT NOT NULL,
            category TEXT NOT NULL,          -- 手机 / IoT / 穿戴配件 / 生活周边
            price_cny REAL NOT NULL,
            is_long_tail INTEGER NOT NULL,   -- 1=长尾/新品, 0=头部爆品
            quality_score REAL NOT NULL
        );

        CREATE TABLE dim_slot (
            slot_id TEXT PRIMARY KEY,
            slot_name TEXT NOT NULL,
            traffic_source TEXT NOT NULL,    -- 算法推荐 / 自然搜索 / 场景导购
            algo_stage TEXT NOT NULL
        );

        CREATE TABLE dwd_ab_assignment (
            exp_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            bucket TEXT NOT NULL,            -- control / treatment
            assign_date TEXT NOT NULL,
            PRIMARY KEY (exp_id, user_id)
        );

        CREATE TABLE dwd_event_log (
            event_id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_date TEXT NOT NULL,
            user_id TEXT NOT NULL,
            item_id TEXT NOT NULL,
            slot_id TEXT NOT NULL,
            exp_bucket TEXT NOT NULL,
            event_name TEXT NOT NULL,        -- exposure / click / add_cart / order / dislike
            position INTEGER NOT NULL,
            gmv_cny REAL NOT NULL DEFAULT 0.0
        );

        CREATE INDEX idx_event_date_slot ON dwd_event_log(event_date, slot_id);
        CREATE INDEX idx_event_user_date ON dwd_event_log(user_id, event_date);
        CREATE INDEX idx_event_name ON dwd_event_log(event_name);
        """
    )

    # 1. 生成 3,000 名活跃用户
    users = []
    for i in range(1, 3001):
        uid = f"U{i:05d}"
        seg = rng.choices(["new_user", "growth_user", "loyal_user"], weights=[0.32, 0.38, 0.30])[0]
        os_t = rng.choices(["Android", "iOS", "Web"], weights=[0.62, 0.28, 0.10])[0]
        tier = rng.choices(["T1", "T2", "T3+"], weights=[0.30, 0.38, 0.32])[0]
        reg_offset = rng.randint(0, 15) if seg == "new_user" else rng.randint(30, 360)
        reg_dt = (date(2026, 3, 1) - timedelta(days=reg_offset)).isoformat()
        users.append((uid, seg, os_t, tier, reg_dt))
    cur.executemany("INSERT INTO dim_user VALUES (?, ?, ?, ?, ?)", users)
    user_map = {u[0]: u for u in users}

    # 2. 生成 120 个商品（24 个头部爆品 + 96 个长尾/新品）
    categories = [
        ("手机", 2499.0, 5499.0),
        ("IoT", 299.0, 2999.0),
        ("穿戴配件", 99.0, 799.0),
        ("生活周边", 49.0, 399.0),
    ]
    items = []
    for i in range(1, 121):
        iid = f"ITM{i:03d}"
        cat, pmin, pmax = categories[(i - 1) % len(categories)]
        is_lt = 0 if i <= 24 else 1
        price = round(rng.uniform(pmin, pmax), 0)
        qscore = round(rng.uniform(0.75, 0.96) if is_lt == 0 else rng.uniform(0.60, 0.92), 2)
        items.append((iid, f"{cat}_{'爆款' if is_lt == 0 else '长尾'}_{i:03d}", cat, price, is_lt, qscore))
    cur.executemany("INSERT INTO dim_item VALUES (?, ?, ?, ?, ?, ?)", items)
    head_items = [it for it in items if it[4] == 0]
    tail_items = [it for it in items if it[4] == 1]

    # 3. 写入 4 个核心流量位
    slots = [
        ("SLOT_HOME_FEED", "首页猜你喜欢", "算法推荐", "多目标精排+重排"),
        ("SLOT_DETAIL_SIM", "商详页相似推荐", "算法推荐", "协同过滤+向量召回"),
        ("SLOT_SEARCH_MIX", "搜索结果混排", "自然搜索", "相关性+个性化重排"),
        ("SLOT_CART_ADDON", "购物车凑单推荐", "场景导购", "关联规则+满减凑单"),
    ]
    cur.executemany("INSERT INTO dim_slot VALUES (?, ?, ?, ?)", slots)

    # 4. 生成两个 A/B 实验分流表
    # 实验 1：EXP_REC_V2（标准 50/50 无偏分流，主策略评估）
    # 实验 2：EXP_SRM_BUG（刻意植入 54.5/45.5 分流偏差，演示 SRM 检验自动告警）
    ab_rows = []
    main_bucket = {}
    for uid, _, _, _, _ in users:
        b1 = "treatment" if rng.random() < 0.50 else "control"
        main_bucket[uid] = b1
        ab_rows.append(("EXP_REC_V2", uid, b1, "2026-03-01"))

        b2 = "treatment" if rng.random() < 0.545 else "control"
        ab_rows.append(("EXP_SRM_BUG", uid, b2, "2026-03-01"))
    cur.executemany("INSERT INTO dwd_ab_assignment VALUES (?, ?, ?, ?)", ab_rows)

    # 5. 生成 2026-03-01 至 2026-03-30 共 30 天神策埋点事件流
    start_dt = date(2026, 3, 1)
    events = []

    slot_base = {
        "SLOT_HOME_FEED":  {"weight": 0.45, "ctr": 0.088, "cart": 0.24, "order": 0.30},
        "SLOT_DETAIL_SIM": {"weight": 0.25, "ctr": 0.115, "cart": 0.14, "order": 0.19},  # 高点击但转化偏低（流量洼地）
        "SLOT_SEARCH_MIX": {"weight": 0.20, "ctr": 0.165, "cart": 0.30, "order": 0.42},  # 高意图自然搜索
        "SLOT_CART_ADDON": {"weight": 0.10, "ctr": 0.095, "cart": 0.36, "order": 0.48},  # 高转化凑单场景
    }
    slot_ids = list(slot_base.keys())
    slot_weights = [slot_base[s]["weight"] for s in slot_ids]

    for day_idx in range(30):
        cur_dt = (start_dt + timedelta(days=day_idx)).isoformat()
        # 每日活跃用户约 620 人；实验组对新客留存有小幅正向拉动
        active_users = []
        for u in users:
            uid, seg, os_t, _, _ = u
            b = main_bucket[uid]
            p_active = 0.28 if seg == "loyal_user" else (0.20 if seg == "growth_user" else 0.15)
            if seg == "new_user" and b == "treatment" and day_idx >= 1:
                p_active += 0.035  # 实验组多目标多样性提升新客次日/7日留存
            if rng.random() < p_active:
                active_users.append(u)

        for u in active_users:
            uid, seg, os_t, _, _ = u
            b = main_bucket[uid]
            n_exp = rng.randint(2, 4)

            for pos in range(1, n_exp + 1):
                sid = rng.choices(slot_ids, weights=slot_weights)[0]
                cfg = slot_base[sid]

                # 长尾探索比例：对照组偏头部爆品(78%头部/22%长尾)，实验组提升长尾曝光(54%头部/46%长尾)
                tail_prob = 0.46 if b == "treatment" else 0.22
                item = rng.choice(tail_items) if rng.random() < tail_prob else rng.choice(head_items)
                iid, _, _, price, _, _ = item

                ctr = cfg["ctr"]
                cart_r = cfg["cart"]
                order_r = cfg["order"]

                # 位置衰减
                ctr *= (1.0 - 0.06 * (pos - 1))

                # 策略异质性效应（HTE）：
                # - 新客/成长客在实验组（多目标+探索）CTR略稳、CVR与加购大幅提升
                # - 高活老客在实验组 CTR 略降（更习惯精准复购），CVR 基本持平
                if b == "treatment":
                    if seg == "new_user":
                        ctr *= 1.06
                        cart_r *= 1.24
                        order_r *= 1.22
                    elif seg == "growth_user":
                        ctr *= 0.99
                        cart_r *= 1.15
                        order_r *= 1.16
                    else:  # loyal_user
                        ctr *= 0.91
                        cart_r *= 1.01
                        order_r *= 1.02

                # 刻意植入业务异动故障：2026-03-22 ~ 03-25 首页猜你喜欢 Android 端 CTR 骤降 45%（模拟召回发版 Bug）
                is_bug_window = ("2026-03-22" <= cur_dt <= "2026-03-25") and sid == "SLOT_HOME_FEED" and os_t == "Android"
                if is_bug_window:
                    ctr *= 0.55

                # 写入曝光事件
                events.append((cur_dt, uid, iid, sid, b, "exposure", pos, 0.0))

                # 负反馈（不感兴趣）：故障期间显著上升
                dislike_p = 0.045 if is_bug_window else (0.008 if b == "treatment" else 0.014)
                if rng.random() < dislike_p:
                    events.append((cur_dt, uid, iid, sid, b, "dislike", pos, 0.0))

                # 点击 -> 加购 -> 下单 漏斗
                if rng.random() < ctr:
                    events.append((cur_dt, uid, iid, sid, b, "click", pos, 0.0))
                    if rng.random() < cart_r:
                        events.append((cur_dt, uid, iid, sid, b, "add_cart", pos, 0.0))
                        if rng.random() < order_r:
                            events.append((cur_dt, uid, iid, sid, b, "order", pos, price))

    cur.executemany(
        """
        INSERT INTO dwd_event_log (
            event_date, user_id, item_id, slot_id, exp_bucket, event_name, position, gmv_cny
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        events,
    )
    conn.commit()

    # 统计概览
    ev_counts = dict(cur.execute("SELECT event_name, COUNT(*) FROM dwd_event_log GROUP BY event_name").fetchall())
    summary = {
        "db_path": str(db_path),
        "users": cur.execute("SELECT COUNT(*) FROM dim_user").fetchone()[0],
        "items": cur.execute("SELECT COUNT(*) FROM dim_item").fetchone()[0],
        "slots": cur.execute("SELECT COUNT(*) FROM dim_slot").fetchone()[0],
        "total_events": len(events),
        "event_breakdown": ev_counts,
        "date_range": "2026-03-01 ~ 2026-03-30",
    }
    conn.close()

    (OUTPUT_DIR / "traffic_warehouse_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return summary


if __name__ == "__main__":
    print(json.dumps(build_traffic_warehouse(), ensure_ascii=False, indent=2))
