"""test_calc.py 的小数据（第一关金标用例）。

每组数据都能用 connector.db.build_small() 装入。期望值由独立子 agent 只看《方案设计》第 5 章和这些数据手算得出，
写在 test_calc.py 中。本文件只放数据，不引用计算脚本。
"""

from __future__ import annotations

from datetime import date, timedelta

CH = ("dine_in", "delivery_a", "delivery_b")


def days(start: str, end: str) -> list[str]:
    d0, d1 = date.fromisoformat(start), date.fromisoformat(end)
    return [(d0 + timedelta(n)).isoformat() for n in range((d1 - d0).days + 1)]


def sale(d: str, seg: str, dish: str, ch: str, sold: int, lost: int = 0, cancelled: int = 0) -> dict:
    return {"date": d, "segment": seg, "dish_id": dish, "channel": ch, "sold": sold, "lost": lost,
            "cancelled": cancelled}


def dish(dish_id: str, name: str, margin: float) -> dict:
    return {"dish_id": dish_id, "name": name, "margin_dine_in": margin,
            "margin_delivery_a": round(margin * 0.7, 2), "margin_delivery_b": round(margin * 0.7, 2)}


def ing(iid: str, name: str, unit: str, shelf: int, ss: float, cost: float, source: str, pack: float,
        moq: int) -> dict:
    return {"ingredient_id": iid, "name": name, "unit": unit, "shelf_life_days": shelf, "safety_stock_days": ss,
            "unit_cost": cost, "source": source, "supplier": "配送中心" if source == "dc" else "直送商",
            "pack_size": pack, "moq_packs": moq}


def recipes(spec: dict) -> list[dict]:
    return [{"dish_id": d, "ingredient_id": i, "qty": q} for d, r in spec.items() for i, q in r.items()]


def lot(lot_id: str, iid: str, qty: float, expiry: str, state: str, eta: str | None,
        received_at: str | None = None, remark: str = "") -> dict:
    return {"lot_id": lot_id, "ingredient_id": iid, "qty": qty, "expiry_date": expiry, "state": state,
            "eta": eta, "received_at": received_at, "remark": remark}


def promo(pid: str, ptype: str, d: str, dish_ids: str, published_at: str) -> dict:
    return {"promo_id": pid, "type": ptype, "channel": "delivery_a", "start_date": d, "end_date": d,
            "dish_ids": dish_ids, "published_at": published_at}


def cal(dates: list[str], rain: dict) -> list[dict]:
    """rain: {date: (rain_forecast, rain_actual)}，未列出的日期预报与实况都是 0。"""
    return [{"date": d, "rain_forecast": rain.get(d, (0, 0))[0], "rain_actual": rain.get(d, (0, 0))[1]}
            for d in dates]


def cells(spec: dict, flags: dict | None = None) -> list[dict]:
    """spec: {(dish, segment, channel): F}；flags: {(dish, segment, channel): True} 表示该单元格标缺数。"""
    flags = flags or {}
    return [{"dish_id": d, "segment": s, "channel": c, "forecast": f, "data_incomplete": bool(flags.get((d, s, c)))}
            for (d, s, c), f in spec.items()]


# ======================================================================
# F 预测（5.2）：as_of = now = 2026-11-18 21:30
#   t1 = 2026-11-19（周四），样本日 10-22、10-29、11-05、11-12
#   t2 = 2026-11-20（周五），样本日 10-23、10-30、11-06、11-13
# ======================================================================

F_NOW = "2026-11-18 21:30"
F_DISHES = [dish("D01", "黄焖鸡", 14), dish("D02", "宫保鸡丁", 13), dish("D03", "香菇滑鸡", 14)]
F_SALES = [
    # t1 链
    sale("2026-10-22", "lunch", "D01", "dine_in", 20), sale("2026-10-29", "lunch", "D01", "dine_in", 10),
    sale("2026-11-05", "lunch", "D01", "dine_in", 12), sale("2026-11-12", "lunch", "D01", "dine_in", 14),
    sale("2026-10-22", "lunch", "D01", "delivery_a", 30), sale("2026-10-29", "lunch", "D01", "delivery_a", 20),
    sale("2026-11-05", "lunch", "D01", "delivery_a", 22), sale("2026-11-12", "lunch", "D01", "delivery_a", 15, 3, 2),
    sale("2026-10-22", "lunch", "D02", "delivery_a", 15), sale("2026-10-29", "lunch", "D02", "delivery_a", 25),
    sale("2026-11-05", "lunch", "D02", "delivery_a", 8), sale("2026-11-12", "lunch", "D02", "delivery_a", 10),
    sale("2026-10-22", "dinner", "D02", "delivery_b", 6), sale("2026-10-29", "dinner", "D02", "delivery_b", 4),
    sale("2026-11-05", "dinner", "D02", "delivery_b", 5),  # 11-12 没有这一单元格的销售行
    # t2 链
    sale("2026-10-23", "lunch", "D03", "delivery_b", 10), sale("2026-10-30", "lunch", "D03", "delivery_b", 11),
    sale("2026-11-06", "lunch", "D03", "delivery_b", 9), sale("2026-11-13", "lunch", "D03", "delivery_b", 10),
    sale("2026-10-23", "lunch", "D03", "delivery_a", 10), sale("2026-10-30", "lunch", "D03", "delivery_a", 20),
    sale("2026-11-06", "lunch", "D03", "delivery_a", 6), sale("2026-11-13", "lunch", "D03", "delivery_a", 4),
    sale("2026-10-23", "lunch", "D03", "dine_in", 5), sale("2026-10-30", "lunch", "D03", "dine_in", 6),
    sale("2026-11-06", "lunch", "D03", "dine_in", 5, 2), sale("2026-11-13", "lunch", "D03", "dine_in", 6),
    sale("2026-10-23", "dinner", "D02", "dine_in", 11), sale("2026-10-30", "dinner", "D02", "dine_in", 7),
    sale("2026-11-06", "dinner", "D02", "dine_in", 7), sale("2026-11-13", "dinner", "D02", "dine_in", 7),
]
F_PROMOTIONS = [
    promo("P1", "full_reduction", "2026-10-29", "D02", "2026-10-26 10:00"),
    promo("P2", "dish_discount", "2026-11-19", "D01", "2026-11-16 10:00"),
    promo("P3", "full_reduction", "2026-11-19", "D01", "2026-11-16 10:00"),
    promo("P4", "dish_discount", "2026-11-20", "D03", "2026-11-19 10:00"),  # as_of 时尚未发布
]
F_CALENDAR = cal(["2026-10-22", "2026-10-23", "2026-10-29", "2026-10-30", "2026-11-05", "2026-11-06",
                  "2026-11-12", "2026-11-13", "2026-11-19", "2026-11-20"],
                 {"2026-10-22": (1, 1), "2026-11-19": (1, 0), "2026-11-20": (1, 1)})
F_TABLES = {"dishes": F_DISHES, "sales": F_SALES, "promotions": F_PROMOTIONS, "calendar": F_CALENDAR}
F_ADJUST = [
    {"dishes": "all", "channels": ["delivery_a", "delivery_b"], "segments": ["lunch"], "coef": 0.7,
     "reason": "隔壁写字楼明天放假，中午外卖估计少三成"},
    {"dishes": ["D02"], "channels": ["delivery_b"], "segments": ["dinner"], "coef": 2.0, "reason": "楼上订了团餐",
     "override": True, "override_reason": "团餐已确认", "confirm_text": "确认按两倍备"},
]

# ======================================================================
# P 要货（5.3）：as_of = now = 2026-11-18 21:30，T = 11-18，A = 11-19；预测单元格直接给定
# ======================================================================

P_NOW = "2026-11-18 21:30"
P_A = "2026-11-19"
P_DISHES = [dish("D01", "黄焖鸡", 14), dish("D02", "宫保鸡丁", 13), dish("D03", "酸菜鱼", 16),
            dish("D04", "麻婆豆腐", 12)]
P_INGREDIENTS = [
    ing("IA", "鸡腿肉", "g", 3, 0.3, 0.02, "dc", 2000, 1),
    ing("IB", "黑鱼片", "g", 2, 0.0, 0.04, "direct", 2000, 4),
    ing("IC", "鸡蛋", "pcs", 10, 0.5, 0.8, "dc", 30, 1),
    ing("ID", "香菇", "g", 4, 0.3, 0.016, "dc", 1000, 1),
    ing("IE", "豆腐", "g", 2, 0.0, 0.006, "direct", 2000, 5),
]
P_RECIPES = recipes({"D01": {"IA": 150, "ID": 30}, "D02": {"IA": 120, "IC": 1}, "D03": {"IB": 200},
                     "D04": {"IE": 250}})
P_LOTS = [
    lot("LA1", "IA", 3000, "2026-11-18", "on_hand", "2026-11-16 08:00", "2026-11-16 08:00"),
    lot("LA2", "IA", 2500, "2026-11-19", "on_hand", "2026-11-17 08:00", "2026-11-17 08:00"),
    lot("LA3", "IA", 3900, "2026-11-21", "in_transit", "2026-11-19 08:00"),
    lot("LA4", "IA", 5000, "2026-11-21", "in_transit", "2026-11-19 14:00"),
    lot("LB1", "IB", 1000, "2026-11-19", "on_hand", "2026-11-18 08:00", "2026-11-18 08:00"),
    lot("LC1", "IC", 70, "2026-11-19", "on_hand", "2026-11-10 08:00", "2026-11-10 08:00"),
    lot("LD1", "ID", 1000, "2026-11-21", "in_transit", "2026-11-18 08:00"),
    lot("LD2", "ID", 500, "2026-11-20", "on_hand", "2026-11-17 08:00", "2026-11-17 08:00"),
    lot("LE1", "IE", 2000, "2026-11-19", "in_transit", "2026-11-18 12:00"),
    lot("LE2", "IE", 3000, "2026-11-18", "on_hand", "2026-11-17 08:00", "2026-11-17 08:00"),
]
P_TABLES = {"dishes": P_DISHES, "ingredients": P_INGREDIENTS, "recipes": P_RECIPES, "lots": P_LOTS}
P_CELLS = cells({
    ("D01", "lunch", "dine_in"): 10.0, ("D01", "lunch", "delivery_a"): 30.5, ("D01", "dinner", "delivery_b"): 19.5,
    ("D02", "lunch", "delivery_a"): 25.0, ("D02", "dinner", "dine_in"): 15.0,
    ("D03", "lunch", "delivery_b"): 6.0, ("D03", "dinner", "delivery_a"): 9.0,
    ("D04", "lunch", "dine_in"): 8.0, ("D04", "dinner", "delivery_a"): 12.0,
}, flags={("D04", "lunch", "dine_in"): True})
P_OVERRIDE = {"IA": 2000, "IC": 60, "ID": 1500}

# ======================================================================
# G 沽清（5.4）
#   G1：now = 2026-11-19 09:45 → 评估 11-19 午市；实盘覆盖 IA = 3500；可用在库由批次算出
#   G2：now = 2026-11-19 14:30 → 评估 11-19 晚市；可用在库直接给定
# ======================================================================

G_DISHES = [dish("D01", "黄焖鸡", 14), dish("D02", "宫保鸡丁", 13), dish("D03", "香菇滑鸡", 14),
            dish("D04", "青椒肉丝", 13)]
G_INGREDIENTS = [
    ing("IA", "鸡腿肉", "g", 3, 0.3, 0.02, "dc", 2000, 1),
    ing("ID", "香菇", "g", 4, 0.3, 0.016, "dc", 1000, 1),
    ing("IG", "青椒", "g", 4, 0.3, 0.008, "dc", 2000, 1),
    ing("IH", "猪里脊", "g", 3, 0.3, 0.03, "dc", 2000, 1),
]
G_RECIPES = recipes({"D01": {"IA": 150, "ID": 30}, "D02": {"IA": 120, "IG": 40}, "D03": {"IA": 130, "ID": 50},
                     "D04": {"IH": 110, "IG": 60}})
G1_NOW = "2026-11-19 09:45"
G1_LOTS = [
    lot("GA1", "IA", 2000, "2026-11-20", "on_hand", "2026-11-18 08:00", "2026-11-18 08:00"),
    lot("GA2", "IA", 4000, "2026-11-21", "in_transit", "2026-11-19 08:00", remark="司机说堵车"),
    lot("GD1", "ID", 600, "2026-11-19", "on_hand", "2026-11-16 08:00", "2026-11-16 08:00"),
    lot("GD2", "ID", 400, "2026-11-22", "in_transit", "2026-11-19 10:00"),
    lot("GG1", "IG", 2000, "2026-11-21", "on_hand", "2026-11-18 08:00", "2026-11-18 08:00"),
    lot("GG2", "IG", 500, "2026-11-22", "in_transit", "2026-11-19 11:00"),
    lot("GH1", "IH", 5000, "2026-11-21", "on_hand", "2026-11-19 08:00", "2026-11-19 08:00"),
    lot("GH2", "IH", 300, "2026-11-18", "on_hand", "2026-11-16 08:00", "2026-11-16 08:00"),
]
G1_OVERRIDE = {"IA": 3500}
G1_R = {
    ("D01", "dine_in"): 6, ("D01", "delivery_a"): 12, ("D01", "delivery_b"): 6,
    ("D02", "dine_in"): 4, ("D02", "delivery_a"): 8, ("D02", "delivery_b"): 4,
    ("D03", "dine_in"): 3, ("D03", "delivery_a"): 5.5, ("D03", "delivery_b"): 2.5,
    ("D04", "dine_in"): 5, ("D04", "delivery_a"): 10, ("D04", "delivery_b"): 5,
}
G1_CURRENT = {"D01": ("on_sale", None), "D02": ("limited", 4), "D03": ("on_sale", None), "D04": ("sold_out", None)}

G2_NOW = "2026-11-19 14:30"
G2_AVAILABLE = {"IA": 7000, "ID": 1200, "IG": 1200, "IH": 5000}
G2_R = {
    ("D01", "dine_in"): 5, ("D01", "delivery_a"): 10, ("D01", "delivery_b"): 5,
    ("D02", "dine_in"): 3, ("D02", "delivery_a"): 6, ("D02", "delivery_b"): 3,
    ("D03", "dine_in"): 2, ("D03", "delivery_a"): 4, ("D03", "delivery_b"): 2,
    ("D04", "dine_in"): 4, ("D04", "delivery_a"): 8, ("D04", "delivery_b"): 4,
}
G2_CURRENT = {"D01": ("limited", 6), "D02": ("limited", 4), "D03": ("sold_out", None), "D04": ("sold_out", None)}

# ======================================================================
# R 复盘（5.5）：now = 2026-11-20 09:30，Y = 2026-11-19（周四），窗口 11-06 至 11-19
# ======================================================================

R_NOW = "2026-11-20 09:30"
R_Y = "2026-11-19"
R_DISHES = [dish("D01", "黄焖鸡", 14), dish("D02", "宫保鸡丁", 13), dish("D03", "酸菜鱼", 16)]
R_INGREDIENTS = [
    ing("IA", "鸡腿肉", "g", 3, 0.3, 0.02, "dc", 2000, 1),
    ing("ID", "香菇", "g", 4, 0.3, 0.016, "dc", 1000, 1),
    ing("IB", "黑鱼片", "g", 2, 0.0, 0.04, "direct", 2000, 4),
]
R_RECIPES = recipes({"D01": {"IA": 150, "ID": 30}, "D02": {"IA": 120}, "D03": {"IB": 200, "ID": 20}})
R_ADJUST = [{"dishes": "all", "channels": ["delivery_a", "delivery_b"], "segments": ["lunch"], "coef": 0.7,
             "reason": "隔壁写字楼明天放假，中午外卖估计少三成"}]
# Y 日：(dish, segment, channel) → (预测 F, sold, lost, cancelled)
R_Y_ROWS = {
    ("D01", "lunch", "dine_in"): (10, 10, 2, 0), ("D01", "lunch", "delivery_a"): (14, 8, 6, 3),
    ("D01", "lunch", "delivery_b"): (7, 5, 4, 3), ("D01", "dinner", "dine_in"): (8, 8, 0, 0),
    ("D01", "dinner", "delivery_a"): (12, 13, 0, 0), ("D01", "dinner", "delivery_b"): (6, 12, 0, 0),
    ("D02", "lunch", "dine_in"): (5, 4, 1, 0), ("D02", "lunch", "delivery_a"): (9, 6, 4, 2),
    ("D02", "lunch", "delivery_b"): (4, 3, 2, 1), ("D02", "dinner", "dine_in"): (4, 4, 0, 0),
    ("D02", "dinner", "delivery_a"): (6, 6, 0, 0), ("D02", "dinner", "delivery_b"): (3, 3, 0, 0),
    ("D03", "lunch", "dine_in"): (3, 3, 0, 0), ("D03", "lunch", "delivery_a"): (6, 5, 0, 0),
    ("D03", "lunch", "delivery_b"): (3, 10, 0, 0), ("D03", "dinner", "dine_in"): (3, 2, 0, 0),
    ("D03", "dinner", "delivery_a"): (5, 9, 0, 0), ("D03", "dinner", "delivery_b"): (2, 2, 0, 0),
}
R_CELLS = cells({k: v[0] for k, v in R_Y_ROWS.items()})
R_SALES = [sale(R_Y, s, d, c, v[1], v[2], v[3]) for (d, s, c), v in R_Y_ROWS.items()] + [
    # 11-12：D01、D02 都有缺货
    sale("2026-11-12", "lunch", "D01", "delivery_a", 10, 2, 1), sale("2026-11-12", "dinner", "D02", "dine_in", 3, 1),
    # 活动日 11-13（周五，D01、D02 满减）的基线样本日与实际；三个活动样本的基线合计 132 份（≥ 100）
    *[sale(d, s, dd, "delivery_a", v) for d in ("2026-10-16", "2026-10-23", "2026-10-30", "2026-11-06")
      for dd, s, v in (("D01", "lunch", 30), ("D01", "dinner", 18), ("D02", "lunch", 24), ("D02", "dinner", 12))],
    sale("2026-11-13", "lunch", "D01", "delivery_a", 54), sale("2026-11-13", "dinner", "D01", "delivery_a", 33),
    sale("2026-11-13", "lunch", "D02", "delivery_a", 42), sale("2026-11-13", "dinner", "D02", "delivery_a", 21),
    # 活动日 11-16（周一，D01 满减）的基线样本日与实际
    *[sale(d, s, "D01", "delivery_a", v) for d in ("2026-10-19", "2026-10-26", "2026-11-02", "2026-11-09")
      for s, v in (("lunch", 30), ("dinner", 18))],
    sale("2026-11-16", "lunch", "D01", "delivery_a", 51), sale("2026-11-16", "dinner", "D01", "delivery_a", 30),
    # 雨天 11-17（周二）的基线样本日与实际
    *[sale(d, "lunch", "D03", c, 4) for d in ("2026-10-20", "2026-10-27", "2026-11-03", "2026-11-10")
      for c in ("dine_in", "delivery_a")],
    sale("2026-11-17", "lunch", "D03", "dine_in", 2), sale("2026-11-17", "lunch", "D03", "delivery_a", 6),
]
R_PROMOTIONS = [
    promo("P1", "full_reduction", "2026-11-13", "D01;D02", "2026-11-10 10:00"),
    promo("P2", "full_reduction", "2026-11-16", "D01", "2026-11-13 10:00"),
]
R_CALENDAR = cal(days("2026-10-14", "2026-11-20"), {"2026-11-17": (1, 1)})
R_WASTE = [
    {"date": "2026-11-19", "ingredient_id": "IB", "lot_id": "RBX", "qty": 1500},
    {"date": "2026-11-19", "ingredient_id": "ID", "lot_id": "RDX", "qty": 200},
    {"date": "2026-11-15", "ingredient_id": "IB", "lot_id": "RBY", "qty": 300},
]
R_LOTS = [
    lot("RA1", "IA", 4000, "2026-11-21", "on_hand", "2026-11-19 08:00", "2026-11-19 14:30"),
    lot("RB1", "IB", 2000, "2026-11-20", "on_hand", "2026-11-19 08:00", "2026-11-19 08:00"),
    lot("RB2", "IB", 2000, "2026-11-20", "in_transit", "2026-11-19 08:00"),
    lot("RD1", "ID", 1000, "2026-11-21", "on_hand", "2026-11-18 08:00", "2026-11-18 10:00"),
    lot("RD2", "ID", 1000, "2026-11-23", "in_transit", "2026-11-20 08:00"),
]
R_TABLES = {"dishes": R_DISHES, "ingredients": R_INGREDIENTS, "recipes": R_RECIPES, "sales": R_SALES,
            "promotions": R_PROMOTIONS, "calendar": R_CALENDAR, "waste": R_WASTE, "lots": R_LOTS}
