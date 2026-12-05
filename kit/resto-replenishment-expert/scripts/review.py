"""复盘校准：对比某日的预测与实际，算损失并归因；按店长要求展示和写入参数差异（《方案设计》5.5）。

用法：
  python3 review.py [--date YYYY-MM-DD]                       复盘（缺省昨天），写 exports/review_<Y>.csv
  python3 review.py --set key=value [--set ...]               只输出参数新旧差异，不写入
  python3 review.py --set key=value --apply --confirm-text "店长原话"   写入 params.json，版本号加一并保留历史

- 预测取 records/plan_<Y>.json；缺失时以 Y − 1 日 21:30 为 as_of 按无调整口径重算并注明。
- metrics() 与 attribute() 是纯函数，回测直接 import，与复盘同口径。
- 可改的键：promo_factor.full_reduction、promo_factor.dish_discount、rain_factor.dine_in、rain_factor.delivery、
  sellout_threshold、restore_margin；调整边界和硬边界是护栏常量，不可改。

摘要 JSON（标准输出，≤ 2 KB）的 data 字段：
  复盘：mode = review；date；source（record | recomputed）；params_version
        metrics      wape_dish、wape_ingredient（无实际需求时为 null）、waste_amount、lost_margin（元）、
                     cancelled：{delivery_a, delivery_b}、composite_cost：{"10", "25", "50"}（元，主档 25）
        occasional   偶发冲击（不宜改参），至多 5 条（延误至多 3 条，其余给需求冲击）：
                     {type: delivery_delay, supplier, ids, eta, received_at（未到为 null）}（同一车合并为一条，
                      按延误时长排序）|
                     {type: demand_shock, segment, channel, forecast, actual, dev}
        systematic   系统性偏差，至多 5 条（因子类至多 3 条，其余给原料类）：
                     {type: promo_factor | rain_factor, key, n, base_total, mult, param, dev, direction, suggested}
                     （mult = 同组 Σ实际 ÷ Σ基线，base_total 为基线合计份数）|
                     {type: ingredient_stockout | ingredient_waste, id, days, last, direction, key, current,
                      suggested: null}（days 为窗口内天数，last 为最近一天；current 为当前安全库存天数；
                      direction：缺货 up，报废 down，安全库存已为 0 时报废来自起订量取整，记 moq）
        counts       {occasional, systematic}：截断前的条数
        omitted      （仅在摘要超过 2 KB 时出现）被省略的字段，依次为 systematic、occasional
        detail_csv   明细路径
  改参：mode = diff（未写入）| applied；version（diff 时为当前版本）或 version_from、version_to；
        diff：[{key, old, new}]
退出码：0 成功；2 自检不通过；3 输入无效或缺数据；1 其他。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import common as C
import forecast as F
from datasource import CLOSE_TIME, DataError, DataSource, connect

Row = Dict[str, Any]
SHOCK_THRESHOLD = 0.4
BIAS_THRESHOLD = 0.15
BIAS_MIN_SAMPLES = 2
BIAS_MIN_BASELINE = 100.0  # 同组基线合计至少 100 份
WINDOW_DAYS = 14
TOP_N = 5


# ---------- 指标（回测共用） ----------

def metrics(cells: Sequence[Row], sales: Sequence[Row], waste: Sequence[Row], master: Row,
            penalties: Sequence[int] = C.PENALTIES) -> Row:
    """单日或多日的复盘指标。cells、sales 按 (date, segment, dish_id, channel) 对齐，缺失一侧按 0。

    原料 WAPE 按日、按原料先对 Σ(实际 − 预测) × 用量 取绝对值，再按单价加权求和。
    """
    fc: Dict[Tuple[str, str, str, str], float] = {}
    for c in cells:
        k = (c["date"], c["segment"], c["dish_id"], c["channel"])
        fc[k] = fc.get(k, 0.0) + float(c["forecast"])
    act: Dict[Tuple[str, str, str, str], float] = {}
    lost_margin, cancelled = 0.0, {ch: 0 for ch in C.DELIVERY}
    dishes, recipes, ings = master["dishes"], master["recipes"], master["ingredients"]
    for r in sales:
        k = (r["date"], r["segment"], r["dish_id"], r["channel"])
        act[k] = act.get(k, 0.0) + float(r["sold"]) + float(r["lost"])
        lost_margin += float(r["lost"]) * float(dishes[r["dish_id"]][f"margin_{r['channel']}"])
        if r["channel"] in cancelled:
            cancelled[r["channel"]] += int(r["cancelled"])
    keys = set(fc) | set(act)
    abs_err = sum(abs(act.get(k, 0.0) - fc.get(k, 0.0)) for k in keys)
    total_act = sum(act.values())
    diff_i: Dict[Tuple[str, str], float] = {}
    act_i: Dict[Tuple[str, str], float] = {}
    for k in keys:
        for iid, q in recipes.get(k[2], {}).items():
            diff_i[(k[0], iid)] = diff_i.get((k[0], iid), 0.0) + (act.get(k, 0.0) - fc.get(k, 0.0)) * q
            act_i[(k[0], iid)] = act_i.get((k[0], iid), 0.0) + act.get(k, 0.0) * q
    num = sum(float(ings[i]["unit_cost"]) * abs(v) for (_, i), v in diff_i.items())
    den = sum(float(ings[i]["unit_cost"]) * v for (_, i), v in act_i.items())
    waste_amount = sum(float(w["qty"]) * float(ings[w["ingredient_id"]]["unit_cost"]) for w in waste)
    n_cancel = sum(cancelled.values())
    return {"wape_dish": abs_err / total_act if total_act > 0 else None,
            "wape_ingredient": num / den if den > 0 else None,
            "waste_amount": waste_amount, "lost_margin": lost_margin, "cancelled": cancelled,
            "composite_cost": {str(p): waste_amount + lost_margin + n_cancel * p for p in penalties},
            "forecast_total": sum(fc.values()), "actual_total": total_act}


def check_metrics(m: Row, checks: C.Checks) -> None:
    checks.non_negative("metrics", m["wape_dish"], m["wape_ingredient"], m["waste_amount"], m["lost_margin"],
                        *m["cancelled"].values())
    n = sum(m["cancelled"].values())
    for p, v in m["composite_cost"].items():
        checks.close(f"composite_cost:{p}", v, m["waste_amount"] + m["lost_margin"] + n * int(p))


# ---------- 归因（回测共用） ----------

def _ts(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%d %H:%M")


def bias_item(key: str, samples: Sequence[Row], param: float) -> Optional[Row]:
    """同组合并计算倍数 Σ实际 ÷ Σ基线；至少 2 个样本、基线合计至少 100 份、与参数偏差严格超过 15% 时，
    给出方向与建议值（该倍数，四舍五入到 2 位）。"""
    base = sum(float(s["baseline"]) for s in samples)
    if len(samples) < BIAS_MIN_SAMPLES or not C.ge(base, BIAS_MIN_BASELINE):
        return None
    mult = sum(float(s["actual"]) for s in samples) / base
    dev = mult / param - 1
    if not C.exceeds(abs(dev), BIAS_THRESHOLD):
        return None
    return {"type": key.split(".")[0], "key": key, "n": len(samples), "base_total": base, "mult": mult,
            "param": param, "dev": dev, "direction": "up" if dev > 0 else "down",
            "suggested": C.round_half_up(mult, 2)}


def _window(y: str) -> List[str]:
    return [C.shift_date(y, -n) for n in range(WINDOW_DAYS - 1, -1, -1)]


def attribute(y: str, cells: Sequence[Row], adjustments: Sequence[Row], sales: Sequence[Row], waste: Sequence[Row],
              lots: Sequence[Row], promotions: Sequence[Row], calendar: Sequence[Row], master: Row,
              params: Optional[Dict[str, Any]] = None) -> Row:
    """偶发冲击与系统性偏差。sales 须覆盖 Y − 41 至 Y（窗口 14 天 + 基线回看 28 天）；calendar 须含实况。

    cells：Y 的预测单元格；adjustments：Y 的调整（来自运行记录，重算时为空）；lots：带 eta / received_at 的批次。
    """
    p = C.merged_params(params)
    promotions, calendar = list(promotions), list(calendar)
    demand = F.demand_index(sales)
    is_regular = F.regular_day_fn(promotions, calendar)
    promo_types = F.promo_days(promotions)
    rainy = F.rain_actuals(calendar)
    dish_ids = sorted(master["dishes"])

    # 偶发：到货延误
    trucks: Dict[Tuple[str, str, str], List[Row]] = {}  # 同一供应商、同一承诺时刻、同一到货时刻视为一车
    for l in lots:
        eta = l.get("eta")
        if not eta or eta[:10] != y:
            continue
        rec = l.get("received_at") if l["state"] == "on_hand" else None
        if l["state"] == "in_transit" or (rec is not None and rec > eta):
            sup = str(master["ingredients"].get(l["ingredient_id"], {}).get("supplier", ""))
            trucks.setdefault((sup, eta, rec or ""), []).append(l)
    delays = []
    for (sup, eta, rec), ls in trucks.items():
        late = float("inf") if not rec else (_ts(rec) - _ts(eta)).total_seconds() / 60
        delays.append((-late, sup, eta, {"type": "delivery_delay", "supplier": sup,
                                         "ids": sorted({l["ingredient_id"] for l in ls}),
                                         "lots": sorted(l["lot_id"] for l in ls), "eta": eta,
                                         "received_at": rec or None}))
    occasional: List[Row] = [d[-1] for d in sorted(delays, key=lambda d: d[:3])]
    # 偶发：无调整作用的「时段 × 渠道」需求冲击
    shocks = []
    for seg in C.SEGMENT_ORDER:
        for ch in C.CHANNELS:
            if any(seg in a["segments"] and ch in a["channels"] for a in adjustments):
                continue
            f = sum(float(c["forecast"]) for c in cells
                    if c.get("date", y) == y and c["segment"] == seg and c["channel"] == ch)
            a = sum(v for (d, s, _, c), v in demand.items() if d == y and s == seg and c == ch)
            if f > 0 and C.exceeds(abs(a - f) / f, SHOCK_THRESHOLD):
                shocks.append({"type": "demand_shock", "segment": seg, "channel": ch, "forecast": f, "actual": a,
                               "dev": (a - f) / f})
    occasional += sorted(shocks, key=lambda s: -abs(s["dev"]))

    # 系统性：活动与雨天倍数。只用基线由至少 2 个常规样本算出的单元格，避免雨天、活动日混进基线
    def sums(x: str, dishes: Iterable[str], channels: Sequence[str]) -> Tuple[float, float]:
        b = a = 0.0
        for seg in C.SEGMENT_ORDER:
            for d in dishes:
                for ch in channels:
                    bl = F.baseline(demand, is_regular, x, seg, d, ch)
                    if bl["data_incomplete"]:
                        continue
                    b += bl["baseline"]
                    a += demand.get((x, seg, d, ch), 0.0)
        return b, a

    window = _window(y)
    samples: Dict[str, List[Row]] = {}
    seen: Set[Tuple[str, str, str]] = set()  # 同一活动类型 × 日期 × 菜品只计一次
    for pr in promotions:
        for x in window:
            if pr["start_date"] <= x <= pr["end_date"] and x not in rainy:
                for d in F.promo_dishes(pr):
                    if d in master["dishes"] and (pr["type"], x, d) not in seen:
                        seen.add((pr["type"], x, d))
                        b, a = sums(x, [d], ["delivery_a"])
                        if b > 0:
                            samples.setdefault(f"promo_factor.{pr['type']}", []).append(
                                {"date": x, "dish_id": d, "baseline": b, "actual": a, "mult": a / b})
    for x in window:
        if x in rainy:
            others = [d for d in dish_ids if not promo_types(x, d)]
            for key, chans in (("rain_factor.dine_in", ["dine_in"]), ("rain_factor.delivery", list(C.DELIVERY))):
                b, a = sums(x, others, chans)
                if b > 0:
                    samples.setdefault(key, []).append({"date": x, "baseline": b, "actual": a, "mult": a / b})
    factor_items = [it for it in (bias_item(k, ss, float(p[k])) for k, ss in sorted(samples.items())) if it]
    factor_items.sort(key=lambda s: -abs(s["dev"]))

    # 系统性：同一原料多日缺货或报废
    lost_by_day: Dict[str, Set[str]] = {}
    for r in sales:
        if r["date"] in window and r["lost"] > 0:
            lost_by_day.setdefault(r["date"], set()).add(r["dish_id"])
    ing_items = []
    for iid in sorted(master["ingredients"]):
        users = {d for d, rec in master["recipes"].items() if iid in rec}
        out_days = [x for x in window if users and users <= lost_by_day.get(x, set())]
        waste_days = sorted({w["date"] for w in waste if w["ingredient_id"] == iid and w["date"] in window
                             and float(w["qty"]) > 0})
        current = float(master["ingredients"][iid]["safety_stock_days"])
        for kind, ds_, direction in (("ingredient_stockout", out_days, "up"),
                                     ("ingredient_waste", waste_days, "down" if current > 0 else "moq")):
            if len(ds_) >= 2:
                ing_items.append({"type": kind, "id": iid, "days": len(ds_), "dates": ds_, "direction": direction,
                                  "key": "safety_stock_days", "current": current, "suggested": None})
    ing_items.sort(key=lambda s: (-s["days"], s["id"], s["type"]))
    return {"occasional": occasional, "systematic": factor_items + ing_items, "samples": samples}


# ---------- 明细与摘要 ----------

DETAIL_HEADER = ["date", "segment", "dish_id", "channel", "forecast", "actual", "abs_error", "sold", "lost", "cancelled"]


def detail_rows(y: str, cells: Sequence[Row], sales: Sequence[Row]) -> List[List[Any]]:
    fc = {(c["segment"], c["dish_id"], c["channel"]): float(c["forecast"]) for c in cells}
    sl = {(r["segment"], r["dish_id"], r["channel"]): r for r in sales}
    rows = []
    for k in sorted(set(fc) | set(sl), key=lambda k: (C.SEGMENT_ORDER.index(k[0]), k[1], C.CHANNELS.index(k[2]))):
        r = sl.get(k, {"sold": 0, "lost": 0, "cancelled": 0})
        a = float(r["sold"]) + float(r["lost"])
        f = fc.get(k, 0.0)
        rows.append([y, k[0], k[1], k[2], round(f, 2), a, round(abs(a - f), 2), r["sold"], r["lost"], r["cancelled"]])
    return rows


ROUND_DIGITS = {"dev": 3, "mult": 3, "suggested": 2, "param": 2, "current": 2}


def _pick(items: Sequence[Row], *first_types: str) -> List[Row]:
    """摘要取前 5 条，两类各至少保留一个位置：first_types 类最多占 3 条，其余留给另一类（不足时互相补位）。"""
    a = [i for i in items if i["type"] in first_types]
    b = [i for i in items if i["type"] not in first_types]
    picked = a[:3] + b[:TOP_N - min(len(a), 3)]
    return picked + a[3:3 + TOP_N - len(picked)]


def _summary_item(item: Row) -> Row:
    out = _round_item(item)
    if "dates" in out:
        out["last"] = out.pop("dates")[-1]
    out.pop("lots", None)
    return out


def _round_item(item: Row) -> Row:
    return {k: round(v, ROUND_DIGITS.get(k, 1)) if isinstance(v, float) else v for k, v in item.items()}


# ---------- 命令行 ----------

def build_parser() -> C.ArgParser:
    p = C.ArgParser(prog="review.py", description=__doc__)
    p.add_argument("--date", help="复盘日期 YYYY-MM-DD，缺省为昨天")
    p.add_argument("--set", action="append", default=[], metavar="KEY=VALUE", help="参数新值，可重复")
    p.add_argument("--apply", action="store_true", help="店长确认后写入 params.json")
    p.add_argument("--confirm-text", help="店长确认原话（--apply 必填）")
    return p


def _params_mode(args: Any) -> Row:
    sets = C.parse_sets(args.set)
    if args.apply:
        ds = DataSource(connect())
        result = C.apply_params(sets, args.confirm_text or "", ds.now)
        return {"mode": "applied", **result}
    diff, version = C.diff_params(sets)
    return {"mode": "diff", "version": version, "diff": diff}


def main(argv: Optional[List[str]] = None) -> Row:
    args = build_parser().parse_args(argv)
    if args.set:
        if args.date:
            raise DataError("BAD_ARGS", "--set 不能与 --date 同时使用")
        return _params_mode(args)
    if args.apply or args.confirm_text:
        raise DataError("BAD_ARGS", "--apply、--confirm-text 须与 --set 一起使用")
    ds = DataSource(connect())
    params, version = C.load_params()
    master = C.load_master(ds)
    checks = C.Checks()
    C.unit_checks(master, checks)
    y = C.shift_date(ds.as_of_date, -1) if args.date is None else args.date
    try:
        y = C.shift_date(y, 0)
    except ValueError:
        raise DataError("BAD_ARGS", f"日期格式应为 YYYY-MM-DD：{args.date!r}") from None
    if f"{y} {CLOSE_TIME}" > ds.as_of:
        raise DataError("BAD_ARGS", f"{y} 的营业数据在当日 {CLOSE_TIME} 收市后才可见")
    sales_y = ds.sales(from_date=y, to_date=y)
    if not sales_y:
        raise DataError("NO_SALES", f"{y} 没有销售数据")
    record = F.load_record(y, list(master["dishes"]))
    if record:
        source, adjustments = "record", record["adjustments"]
        cells = [{**c, "date": y} for c in record["forecast"]]
    else:
        source, adjustments = "recomputed", []
        past = DataSource(ds.conn, f"{C.shift_date(y, -1)} {C.ORDER_TIME}")
        cells = F.forecast_from_source(past, y, params=params, dish_ids=list(master["dishes"]))
    waste_all = ds.waste()
    m = metrics(cells, sales_y, [w for w in waste_all if w["date"] == y], master)
    check_metrics(m, checks)
    start = C.shift_date(y, -(WINDOW_DAYS - 1) - max(F.SAMPLE_LAGS))
    att = attribute(y, cells, adjustments, ds.sales(from_date=start, to_date=y), waste_all, ds.lots(),
                    ds.promotions(), ds.calendar(from_date=start, to_date=y), master, params)
    checks.raise_if_failed()
    path = C.exports_dir() / f"review_{y}.csv"
    data = {"mode": "review", "date": y, "source": source, "params_version": version,
            "metrics": {"wape_dish": None if m["wape_dish"] is None else round(m["wape_dish"], 3),
                        "wape_ingredient": None if m["wape_ingredient"] is None else round(m["wape_ingredient"], 3),
                        "waste_amount": round(m["waste_amount"], 2), "lost_margin": round(m["lost_margin"], 2),
                        "cancelled": m["cancelled"],
                        "composite_cost": {k: round(v, 2) for k, v in m["composite_cost"].items()}},
            "occasional": [_summary_item(i) for i in _pick(att["occasional"], "delivery_delay")],
            "systematic": [_summary_item(i) for i in _pick(att["systematic"], "promo_factor", "rain_factor")],
            "counts": {"occasional": len(att["occasional"]), "systematic": len(att["systematic"])},
            "detail_csv": C.display_path(path)}
    C.fit_summary(data, ("systematic", "occasional"))  # 先确认摘要合规，再写明细
    C.write_csv(path, DETAIL_HEADER, detail_rows(y, cells, sales_y))
    return data


if __name__ == "__main__":
    raise SystemExit(C.run_cli(main))
