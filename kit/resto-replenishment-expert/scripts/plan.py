"""备货建议：预测次日需求并生成要货单（《方案设计》5.2、5.3）。

用法：
  python3 plan.py [--adjust JSON] [--stock-override I01=3500 ...] [--forecast-only] [--finalize] [--as-of "YYYY-MM-DD HH:MM"]

- 下单日 T = as_of 日期（缺省为连接器当前时点），到货日 A = T + 1；只导出文件，不下单。
- --adjust：店长口头信息转成的调整参数，JSON 列表（见 5.2）；越界须 override。
- --stock-override：口头实盘（单位同原料：g 或个），可重复。
- --forecast-only：只给预测，不展开要货单。
- --finalize：店长确认后导出 exports/order_<A>.csv、exports/brief_<A>.html，写 records/plan_<A>.json。
  不带 --finalize 时不写任何文件。

摘要 JSON（标准输出，≤ 2 KB）的 data 字段：
  mode            forecast_only | plan | finalized
  as_of, order_date, arrival_date, store, params_version
  forecast        total：A 日预测合计（份）；by：{lunch|dinner: {dine_in, delivery_a, delivery_b}}；
                  last_week：上周同日实际需求，同结构（无数据为 null）；by_dish：{dish_id: 全天预测合计}；
                  confidence：{high, medium, low} 单元格数；
                  data_incomplete：有单元格标缺数的菜品
  factors         promo：[{dish_id, types, factor}]（仅 delivery_a）；rain：{forecast: 1|0|null, dine_in, delivery}
  adjustments     [{dishes, channels, segments, coef, override}]（原话见运行记录）
  overrides       采用的口头实盘：{原料编号: 带单位的数量}，便于核对单位
  order           （forecast_only 时无）cols：lines 的列名 [id, name, qty, packs, src, amt, risk]；
                  lines：每种原料一行（数组，按 cols 排列），qty 为带单位的要货量（如 "12.0 kg"、"30 枚"），
                  amt 为金额（元）；amount：{dc, direct, total}（元）；risks：{原料编号: 风险依据}（只含风险行）
  files           （finalized 时）{csv, html, record}
  omitted         （仅在摘要超过 2 KB 时出现）被省略的字段，依次为 forecast.last_week、forecast.by_dish、
                  adjustments、factors、order.risks；详情见导出文件
退出码：0 成功；2 自检不通过；3 输入无效或缺数据（如 RECIPE_MISSING、ADJUST_*）；1 其他。
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

import common as C
import forecast as F
from datasource import DataError, DataSource, connect

Row = Dict[str, Any]


# ---------- 纯函数 ----------

def gross_demand(cells: Sequence[Row], recipes: Dict[str, Dict[str, float]]) -> Dict[str, float]:
    """G_i = Σ F × 配方用量。"""
    g: Dict[str, float] = {}
    for c in cells:
        for iid, q in recipes.get(c["dish_id"], {}).items():
            g[iid] = g.get(iid, 0.0) + float(c["forecast"]) * q
    return g


def is_overdue(lot: Row, as_of: str) -> bool:
    return lot["state"] == "in_transit" and lot.get("eta") is not None and lot["eta"] < as_of


def usable_lots(lots: Sequence[Row], arrival_date: str, as_of: str) -> Tuple[List[Row], List[Row]]:
    """(计入 U 的批次, 逾期在途批次)。U = 到期日 ≥ A 的在库 + 未逾期、eta ≤ A 08:00、到期日 ≥ A 的在途。"""
    arrival_ts = f"{arrival_date} {C.ARRIVAL_TIME}"
    usable, overdue = [], []
    for lot in lots:
        if lot["state"] == "on_hand":
            if lot["expiry_date"] >= arrival_date:
                usable.append(lot)
        elif is_overdue(lot, as_of):
            overdue.append(lot)
        elif lot.get("eta") and lot["eta"] <= arrival_ts and lot["expiry_date"] >= arrival_date:
            usable.append(lot)
    return usable, overdue


def projected_waste(usable: Sequence[Row], new_qty: float, daily_g: float, arrival_date: str, shelf_life: int) -> float:
    """从 A 日起每天按 G 以 FIFO 消耗 U 与新批次，到期批次于到期日收市报废，累计到 A + 保质期 − 1。"""
    horizon = C.shift_date(arrival_date, shelf_life - 1)
    stock = [[l["expiry_date"], 0, l["lot_id"], float(l["qty"])] for l in usable]
    if new_qty > 0:
        stock.append([horizon, 1, "~new", float(new_qty)])
    stock.sort()
    waste, day = 0.0, arrival_date
    while day <= horizon:
        need = daily_g
        for s in stock:
            if need <= 0:
                break
            if s[3] > 0 and s[0] >= day:
                take = min(s[3], need)
                s[3] -= take
                need -= take
        for s in stock:
            if s[0] == day and s[3] > 0:
                waste += s[3]
                s[3] = 0.0
        day = C.shift_date(day, 1)
    return waste


def packs_for(net: float, pack_size: float, moq_packs: int) -> int:
    if net <= C.EPS:
        return 0
    return max(int(math.ceil(net / pack_size - C.EPS)), int(moq_packs))


def order_lines(cells: Sequence[Row], master: Row, lots: Sequence[Row], arrival_date: str, as_of: str) -> List[Row]:
    """每种原料一行：G、U、SS、N、包数、要货量、金额、预计报废、风险与依据。lots 为（实盘覆盖后的）当前批次。"""
    g = gross_demand(cells, master["recipes"])
    incomplete_dishes = {c["dish_id"] for c in cells if c.get("data_incomplete")}
    lines = []
    for iid, ing in sorted(master["ingredients"].items(), key=lambda kv: (kv[1]["source"] != "dc", kv[0])):
        mine = [l for l in lots if l["ingredient_id"] == iid]
        usable, overdue = usable_lots(mine, arrival_date, as_of)
        G = g.get(iid, 0.0)
        U = sum(float(l["qty"]) for l in usable)
        ss = float(ing["safety_stock_days"]) * G
        net = G + ss - U
        packs = packs_for(net, float(ing["pack_size"]), int(ing["moq_packs"]))
        qty = packs * float(ing["pack_size"])
        waste = projected_waste(usable, qty, G, arrival_date, int(ing["shelf_life_days"]))
        users = sorted(d for d, r in master["recipes"].items() if iid in r)
        bad = sorted(set(users) & incomplete_dishes)
        unit = ing["unit"]
        pack = float(ing["pack_size"])
        by_moq = packs > 0 and math.ceil(net / pack - C.EPS) < packs
        if bad:
            risk, why = "data_incomplete", f"缺数菜品 {'、'.join(bad)}"
        elif overdue:
            risk = "stockout_risk"
            why = f"逾期在途 {len(overdue)} 批 {C.fmt_qty(sum(float(l['qty']) for l in overdue), unit)}"
        elif waste > C.EPS:
            risk, why = "overstock_risk", f"预计报废 {C.fmt_qty(waste, unit)}" + ("（起订量取整）" if by_moq else "")
        else:
            risk, why = "none", ""
        if packs == 0:
            rounding = "（≤ 0，不要货）"
        else:
            rounding = f" → {packs} 包 × {C.fmt_qty(pack, unit)}" + ("（按起订量）" if by_moq else "")
        basis = (f"毛需求 {C.fmt_qty(G, unit)}；可用 {C.fmt_qty(U, unit)}；安全库存 {C.fmt_qty(ss, unit)}；"
                 f"净需求 {C.fmt_qty(max(net, 0.0), unit)}{rounding}" + (f"；{why}" if why else ""))
        lines.append({"ingredient_id": iid, "name": ing["name"], "unit": unit, "source": ing["source"],
                      "supplier": ing["supplier"], "gross": G, "usable": U, "safety_stock": ss, "net": net,
                      "pack_size": float(ing["pack_size"]), "moq_packs": int(ing["moq_packs"]), "packs": packs,
                      "qty": qty, "unit_cost": float(ing["unit_cost"]), "amount": qty * float(ing["unit_cost"]),
                      "projected_waste": waste, "risk": risk, "risk_basis": why, "basis": basis,
                      "usable_lots": [l["lot_id"] for l in usable], "overdue_lots": [l["lot_id"] for l in overdue]})
    return lines


def check_order(lines: Sequence[Row], checks: C.Checks) -> None:
    for l in lines:
        iid = l["ingredient_id"]
        checks.non_negative(iid, l["gross"], l["usable"], l["safety_stock"], l["qty"], l["amount"],
                            l["projected_waste"])
        if l["packs"] > 0:
            checks.add(f"pack_multiple:{iid}", abs(l["qty"] / l["pack_size"] - round(l["qty"] / l["pack_size"])) < 1e-6)
            checks.add(f"moq:{iid}", l["packs"] >= l["moq_packs"])
        if l["unit"] == "pcs":
            checks.add(f"unit_qty:{iid}", float(l["qty"]).is_integer())


def check_forecast(cells: Sequence[Row], by: Dict[str, Dict[str, float]], total: float, checks: C.Checks) -> None:
    checks.non_negative("forecast", *(c["forecast"] for c in cells))
    checks.close("forecast_total", total, sum(c["forecast"] for c in cells))
    checks.close("forecast_breakdown", total, sum(v or 0.0 for seg in by.values() for v in seg.values()))


# ---------- 摘要与文件 ----------

def _by_segment_channel(values: Dict[Tuple[str, str], float]) -> Dict[str, Dict[str, Any]]:
    return {s: {c: values.get((s, c)) for c in C.CHANNELS} for s in C.SEGMENT_ORDER}


def forecast_summary(cells: Sequence[Row], last_week: Dict[Tuple[str, str], float]) -> Row:
    agg: Dict[Tuple[str, str], float] = {}
    for c in cells:
        agg[(c["segment"], c["channel"])] = agg.get((c["segment"], c["channel"]), 0.0) + c["forecast"]
    conf = {"high": 0, "medium": 0, "low": 0}
    for c in cells:
        conf[c["confidence"]] += 1
    by_dish: Dict[str, float] = {}
    for c in cells:
        by_dish[c["dish_id"]] = by_dish.get(c["dish_id"], 0.0) + c["forecast"]
    return {"total": sum(c["forecast"] for c in cells),
            "by": _by_segment_channel(agg),
            "by_dish": by_dish,
            "last_week": _by_segment_channel(last_week),
            "confidence": conf,
            "data_incomplete": sorted({c["dish_id"] for c in cells if c["data_incomplete"]})}


def _round_tree(x: Any, nd: int = 1) -> Any:
    if isinstance(x, float):
        return round(x, nd)
    if isinstance(x, dict):
        return {k: _round_tree(v, nd) for k, v in x.items()}
    if isinstance(x, list):
        return [_round_tree(v, nd) for v in x]
    return x


def last_week_actual(ds: DataSource, target_date: str) -> Dict[Tuple[str, str], float]:
    d = C.shift_date(target_date, -7)
    out: Dict[Tuple[str, str], float] = {}
    for r in ds.sales(from_date=d, to_date=d):
        out[(r["segment"], r["channel"])] = out.get((r["segment"], r["channel"]), 0.0) + r["sold"] + r["lost"]
    return out


def render_brief(summary: Row, lines: Sequence[Row], adjustments: Sequence[Row]) -> str:
    seg_name = {"lunch": "午市", "dinner": "晚市"}
    fc = summary["forecast"]
    rows = [[seg_name[s], c, f"{fc['by'][s][c]:.1f}",
             "" if fc["last_week"][s][c] is None else f"{fc['last_week'][s][c]:.0f}"]
            for s in C.SEGMENT_ORDER for c in C.CHANNELS]
    sections = [("预测（份）", C.html_table(["时段", "渠道", "预测", "上周同日实际"], rows, num_cols=(2, 3)))]
    fac = summary["factors"]
    fac_rows = [[f"活动 {p['dish_id']}", "、".join(p["types"]), f"delivery_a × {p['factor']:.2f}"] for p in fac["promo"]]
    if fac["rain"]["forecast"] == 1:
        fac_rows.append(["雨天预报", "", f"堂食 × {fac['rain']['dine_in']:.2f}，外卖 × {fac['rain']['delivery']:.2f}"])
    for a in adjustments:
        scope = f"{'全部菜品' if a['dishes'] == 'all' else '、'.join(a['dishes'])} / {'、'.join(a['channels'])} / " \
                f"{'、'.join(seg_name[s] for s in a['segments'])}"
        fac_rows.append([("越界调整（已确认）" if a["override"] else "店长调整"), scope,
                         f"× {a['coef']:.2f}；{a['reason']}" + (f"；确认：{a['confirm_text']}" if a["override"] else "")])
    sections.append(("因子与调整", C.html_table(["项", "范围", "说明"], fac_rows)))
    for src, title in (("dc", "要货单：配送中心"), ("direct", "要货单：直送")):
        sel = [l for l in lines if l["source"] == src]
        sections.append((title, C.html_table(
            ["原料", "供应商", "要货量", "包数", "金额（元）", "风险", "依据"],
            [[f"{l['ingredient_id']} {l['name']}", l["supplier"], C.fmt_qty(l["qty"], l["unit"]), l["packs"],
              f"{l['amount']:.2f}", l["risk"], l["basis"]] for l in sel], num_cols=(2, 3, 4))))
    amt = summary["order"]["amount"]
    sub = (f"{summary.get('store', '')}｜下单 {summary['order_date']} {C.ORDER_TIME}，到货 {summary['arrival_date']} "
           f"{C.ARRIVAL_TIME}｜金额：配送中心 {amt['dc']:.2f} 元，直送 {amt['direct']:.2f} 元，合计 {amt['total']:.2f} 元"
           f"｜只导出，提交配送中心审核｜参数版本 {summary['params_version']}")
    return C.render_html(f"次日要货简报 {summary['arrival_date']}", sub, sections)


ORDER_COLS = ("id", "name", "qty", "packs", "src", "amt", "risk")
OPTIONAL = ("forecast.last_week", "forecast.by_dish", "adjustments", "factors", "order.risks")
CSV_HEADER = ["source", "supplier", "ingredient_id", "name", "unit", "gross_demand", "available", "safety_stock",
              "net_demand", "pack_size", "moq_packs", "packs", "qty", "unit_cost", "amount", "projected_waste",
              "risk", "basis"]


def csv_rows(lines: Sequence[Row]) -> List[List[Any]]:
    return [[l["source"], l["supplier"], l["ingredient_id"], l["name"], l["unit"], round(l["gross"], 1),
             round(l["usable"], 1), round(l["safety_stock"], 1), round(l["net"], 1), l["pack_size"], l["moq_packs"],
             l["packs"], l["qty"], l["unit_cost"], round(l["amount"], 2), round(l["projected_waste"], 1), l["risk"],
             l["basis"]] for l in lines]


# ---------- 命令行 ----------

def build_parser() -> C.ArgParser:
    p = C.ArgParser(prog="plan.py", description=__doc__)
    p.add_argument("--as-of", help="决策时点 YYYY-MM-DD HH:MM，缺省为连接器当前时点")
    p.add_argument("--adjust", action="append", default=[], help="调整参数 JSON 列表（只传一次，多条放在同一个列表里）")
    p.add_argument("--stock-override", action="append", default=[], metavar="ID=QTY", help="口头实盘，可重复")
    p.add_argument("--forecast-only", action="store_true", help="只给预测")
    p.add_argument("--finalize", action="store_true", help="店长确认后导出要货单、简报并写运行记录")
    return p


def main(argv: Optional[List[str]] = None) -> Row:
    args = build_parser().parse_args(argv)
    if args.forecast_only and args.finalize:
        raise DataError("BAD_ARGS", "--forecast-only 与 --finalize 不能同时使用")
    ds = DataSource(connect(), args.as_of)
    params, version = C.load_params()
    master = C.load_master(ds)
    checks = C.Checks()
    C.unit_checks(master, checks)
    if len(args.adjust) > 1:
        raise DataError("BAD_ARGS", "--adjust 只能传一次：多条调整放在同一个 JSON 列表里")
    adjustments = F.validate_adjustments(args.adjust[0] if args.adjust else None, list(master["dishes"]))
    overrides = C.parse_stock_override(args.stock_override, master["ingredients"])
    order_date = ds.as_of_date
    arrival = C.shift_date(order_date, 1)
    cells = F.forecast_from_source(ds, arrival, adjustments=adjustments, params=params, dish_ids=list(master["dishes"]))
    fc = forecast_summary(cells, last_week_actual(ds, arrival))
    check_forecast(cells, fc["by"], fc["total"], checks)
    calendar = ds.calendar(from_date=arrival, to_date=arrival)
    data: Row = {
        "mode": "forecast_only", "as_of": ds.as_of, "order_date": order_date, "arrival_date": arrival,
        "store": ds.meta().get("store_name", ""), "params_version": version, "forecast": _round_tree(fc),
        "factors": {"promo": F.promotions_on(ds.promotions(), arrival, params),
                    "rain": {"forecast": F.rain_forecast_on(calendar, arrival),
                             "dine_in": params["rain_factor.dine_in"], "delivery": params["rain_factor.delivery"]}},
        "adjustments": [{"dishes": a["dishes"], "channels": a["channels"], "segments": a["segments"],
                         "coef": a["coef"], "override": a["override"]} for a in adjustments],
        "overrides": {i: C.fmt_qty(q, master["ingredients"][i]["unit"]) for i, q in overrides.items()},
    }
    if args.forecast_only:
        checks.raise_if_failed()
        return C.fit_summary(data, OPTIONAL)
    lots = C.apply_stock_override(ds.lots(), overrides, master["ingredients"], ds.as_of)
    lines = order_lines(cells, master, lots, arrival, ds.as_of)
    check_order(lines, checks)
    amount = {src: sum(l["amount"] for l in lines if l["source"] == src) for src in ("dc", "direct")}
    amount["total"] = amount["dc"] + amount["direct"]
    checks.close("amount_total", amount["total"], sum(l["amount"] for l in lines))
    checks.raise_if_failed()
    data["mode"] = "plan"
    data["order"] = {
        "cols": list(ORDER_COLS),
        "lines": [[l["ingredient_id"], l["name"], C.fmt_qty(l["qty"], l["unit"]), l["packs"], l["source"],
                   round(l["amount"], 2), l["risk"]] for l in lines],
        "amount": {k: round(v, 2) for k, v in amount.items()},
        "risks": {l["ingredient_id"]: l["risk_basis"] for l in lines if l["risk"] != "none"},
    }
    if not args.finalize:
        return C.fit_summary(data, OPTIONAL)
    record = {"target_date": arrival, "as_of": ds.as_of, "params_version": version,
              "adjustments": F.public_adjustments(adjustments),
              "forecast": [{k: c[k] for k in ("segment", "dish_id", "channel", "forecast", "baseline", "promo_factor",
                                              "rain_factor", "adjust_coef", "confidence", "data_incomplete")}
                           for c in cells],
              "order": [{k: l[k] for k in ("ingredient_id", "source", "packs", "qty", "amount", "projected_waste",
                                           "risk")} for l in lines]}
    page = render_brief(data, lines, adjustments)
    rec_path, csv_path = C.record_path(arrival), C.exports_dir() / f"order_{arrival}.csv"
    html_path = C.exports_dir() / f"brief_{arrival}.html"
    data["mode"] = "finalized"
    data["files"] = {"csv": C.display_path(csv_path), "html": C.display_path(html_path),
                     "record": C.display_path(rec_path)}
    C.fit_summary(data, OPTIONAL)  # 先确认摘要合规，再写文件
    C.write_csv(csv_path, CSV_HEADER, csv_rows(lines))
    C.write_html(html_path, page)
    C.write_json(rec_path, record)  # 运行记录最后写：它是「已确认」的提交点，guard、review 据此取预测
    return data


if __name__ == "__main__":
    raise SystemExit(C.run_cli(main))
