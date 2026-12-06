"""沽清联动：按库存（或口头实盘）算每道菜本时段还能做几份，给出渠道建议（《方案设计》5.4）。

用法：
  python3 guard.py [--stock-override I01=3500 ...]

- 时点为连接器当前时点 now；只评估一个时段：now 在 [开始, 结束) 内为当前时段，否则为下一个时段（21:00 后为次日午市）。
- 剩余需求优先取 records/ 中该日已确认的预测（含店长调整），没有时按无调整口径重算。
- 只给建议、不改状态：delivery_a 的动作交给 preview_dish_status / execute_dish_status；有动作时写
  exports/guard_<日期>_<时段>.html 卡片。

摘要 JSON（标准输出，≤ 2 KB）的 data 字段：
  as_of, date, segment, params_version
  window          评估区间 [HH:MM, HH:MM]：开市前为整个时段；营业中从当前时刻起，剩余需求按剩余时长折算
  source          record（运行记录中的确认预测）| recomputed（无调整口径重算）
  overrides       采用的口头实盘：{原料编号: 带单位的数量}，便于核对单位
  overdue         逾期在途（到货前不计入可用量，不含配送单备注原文）：{原料编号: [批次数, 合计量, 最早承诺到货]}
  short           可用在库低于本时段需求 × 恢复余量的原料：{原料编号: [可用在库, 本时段需求]}（单位同原料）
  dishes          覆盖率 < 1 或有动作的菜：[{id, R, cov, lim, P, alloc, out}]：R 本时段需求（份），cov = c_d，
                  lim 限制原料，P 可做份数，alloc = [dine_in, delivery_a, delivery_b] 分得份数（c_d = 1 时为 null），
                  out 预计售罄时刻 HH:MM
  actions         delivery_a 的动作，可直接作为 preview_dish_status 的 items：[{dish_id, target_status, limit_qty?}]，
                  只有 limited 带 limit_qty
  reminders       delivery_b 的手动操作提醒：{dish_id: "limited:6" | "sold_out" | "on_sale"}
  notices         堂食告知：{dish_id: 堂食分得的可售份数 | "on_sale"（恢复正常供应）}
  card            卡片路径（无动作时为 null）
  omitted         （仅在摘要超过 2 KB 时出现）被省略的字段，依次为 short、dishes；详情见卡片
退出码：0 成功；2 自检不通过；3 输入无效或缺数据（如 RECIPE_MISSING）；1 其他。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple

import common as C
import forecast as F
from datasource import SEGMENTS, DataSource, connect

Row = Dict[str, Any]
Status = Tuple[str, Optional[int]]


# ---------- 纯函数 ----------

def segment_at(as_of: str) -> Tuple[str, str]:
    """(评估日期, 时段)。"""
    day, hm = as_of[:10], as_of[11:16]
    if hm < SEGMENTS["lunch"][1]:
        return day, "lunch"
    if hm < SEGMENTS["dinner"][1]:
        return day, "dinner"
    return C.shift_date(day, 1), "lunch"


def evaluation_window(as_of: str, day: str, segment: str) -> Tuple[Tuple[str, str], float]:
    """(评估区间, 剩余需求比例)。营业中从当前时刻起，剩余需求 = 时段预测 × 剩余时长 ÷ 时段时长（需求均匀）。"""
    start, end = SEGMENTS[segment]
    hm = as_of[11:16]
    if as_of[:10] != day or hm < start:
        return (start, end), 1.0
    t = lambda x: datetime.strptime(x, "%H:%M")  # noqa: E731
    return (hm, end), (t(end) - t(hm)).total_seconds() / (t(end) - t(start)).total_seconds()


def available_stock(lots: Sequence[Row], day: str, segment: str, as_of: str) -> Tuple[Dict[str, float], List[Row]]:
    """可用在库 = 到期日 ≥ day 的在库 + 未逾期、eta ≤ 时段开始、到期日 ≥ day 的在途。返回（按原料汇总, 逾期在途）。"""
    start = f"{day} {SEGMENTS[segment][0]}"
    avail: Dict[str, float] = {}
    overdue = []
    for l in lots:
        ok = False
        if l["state"] == "on_hand":
            ok = l["expiry_date"] >= day
        elif l.get("eta") is not None and l["eta"] < as_of:
            overdue.append(l)
        elif l.get("eta") is not None:
            ok = l["eta"] <= start and l["expiry_date"] >= day
        if ok:
            avail[l["ingredient_id"]] = avail.get(l["ingredient_id"], 0.0) + float(l["qty"])
    return avail, overdue


def _target(share: int, covered: bool, restorable: bool, current: Status, threshold: int) -> Status:
    if not covered:
        return ("limited", share) if share >= threshold else ("sold_out", None)
    if restorable:
        return ("on_sale", None)
    return current


def assess(R: Dict[Tuple[str, str], float], available: Dict[str, float], recipes: Dict[str, Dict[str, float]],
           current: Dict[str, Status], params: Optional[Dict[str, Any]] = None, *,
           segment_window: Tuple[str, str]) -> Row:
    """纯函数。R：{(dish_id, channel): 剩余需求}；available：{原料: 可用在库}；current：{dish_id: delivery_a 当前状态}；
    segment_window：评估区间 (HH:MM, HH:MM)，用于预计售罄时刻（开市前为整个时段，营业中为当前时刻至收市）。

    返回 {ingredients: {id: {avail, need, cov, restorable}}, dishes: [...], actions, reminders, notices}。
    """
    p = C.merged_params(params)
    threshold, margin = int(p["sellout_threshold"]), float(p["restore_margin"])
    r_dish = {d: sum(float(R.get((d, c), 0.0)) for c in C.CHANNELS) for d in recipes}
    need: Dict[str, float] = {}
    for d, rec in recipes.items():
        for iid, q in rec.items():
            need[iid] = need.get(iid, 0.0) + r_dish[d] * q
    ing = {}
    for iid, n in need.items():
        a = float(available.get(iid, 0.0))
        ing[iid] = {"avail": a, "need": n, "cov": 1.0 if n <= 0 or C.ge(a, n) else a / n,
                    "restorable": n <= 0 or C.ge(a, n * margin)}
    start, end = (datetime.strptime(t, "%H:%M") for t in segment_window)
    minutes = (end - start).total_seconds() / 60
    dishes, actions, reminders, notices = [], [], [], []
    for d in sorted(recipes):
        rd = r_dish[d]
        lim, cov = None, 1.0
        for iid in sorted(recipes[d]):
            if ing[iid]["cov"] < cov:
                lim, cov = iid, ing[iid]["cov"]
        makeable = C.floor_eps(cov * rd)
        covered = cov >= 1.0
        # 恢复还要求每种原料至少够做 1 份：本时段需求为 0 时覆盖率按 1 计，否则会把做不出的菜恢复在售
        restorable = all(ing[i]["restorable"] and C.ge(ing[i]["avail"], q) for i, q in recipes[d].items())
        if not covered:
            share_a = C.floor_eps(makeable * R.get((d, "delivery_a"), 0.0) / rd) if rd > 0 else 0
            share_b = C.floor_eps(makeable * R.get((d, "delivery_b"), 0.0) / rd) if rd > 0 else 0
            alloc = {"dine_in": makeable - share_a - share_b, "delivery_a": share_a, "delivery_b": share_b}
            sellout = (start + timedelta(minutes=int(cov * minutes + C.EPS))).strftime("%H:%M")
        else:
            alloc, sellout = None, None
        now_a = current.get(d, ("on_sale", None))
        target_a = _target(alloc["delivery_a"] if alloc else 0, covered, restorable, now_a, threshold)
        entry = {"dish_id": d, "demand": rd, "coverage": cov, "limiting": lim, "makeable": makeable, "alloc": alloc,
                 "sellout_at": sellout, "current": now_a, "target": target_a, "action": target_a != now_a}
        dishes.append(entry)
        if entry["action"]:
            actions.append({"channel": "delivery_a", "dish_id": d, "target_status": target_a[0],
                            "limit_qty": target_a[1]})
            target_b = _target(alloc["delivery_b"] if alloc else 0, covered, restorable, now_a, threshold)
            reminders.append({"channel": "delivery_b", "dish_id": d, "target_status": target_b[0],
                              "limit_qty": target_b[1]})
            notices.append({"dish_id": d, "makeable": alloc["dine_in"] if alloc else None})
    return {"ingredients": ing, "dishes": dishes, "actions": actions, "reminders": reminders, "notices": notices}


def check_assessment(result: Row, checks: C.Checks) -> None:
    for d in result["dishes"]:
        checks.non_negative(d["dish_id"], d["demand"], d["makeable"], *((d["alloc"] or {}).values()))
        if d["alloc"]:
            checks.add(f"alloc_le_makeable:{d['dish_id']}", sum(d["alloc"].values()) <= d["makeable"])
    for iid, v in result["ingredients"].items():
        checks.non_negative(iid, v["avail"], v["need"])
    checks.add("actions_delivery_a_only", all(a["channel"] == "delivery_a" for a in result["actions"]))
    for a in result["actions"] + result["reminders"]:
        ok = (a["target_status"] == "limited") == (a["limit_qty"] is not None and a["limit_qty"] >= 1)
        checks.add(f"limit_qty:{a['dish_id']}", ok and a["target_status"] in ("on_sale", "limited", "sold_out"))


# ---------- 摘要与卡片 ----------

def _status_text(s: Status) -> str:
    return f"{s[0]}:{s[1]}" if s[0] == "limited" else s[0]


def render_card(data: Row, result: Row, names: Dict[str, str], overdue: Sequence[Row]) -> str:
    seg_name = {"lunch": "午市", "dinner": "晚市"}
    shown = [d for d in result["dishes"] if d["action"] or d["coverage"] < 1]
    rows = [[f"{d['dish_id']} {names.get(d['dish_id'], '')}", f"{d['demand']:.1f}", f"{d['coverage'] * 100:.1f}%",
             d["limiting"] or "", d["makeable"],
             "" if not d["alloc"] else f"{d['alloc']['dine_in']} / {d['alloc']['delivery_a']} / {d['alloc']['delivery_b']}",
             d["sellout_at"] or ""] for d in shown]
    sections = [("受影响菜品", C.html_table(["菜品", "需求（份）", "覆盖率", "限制原料", "可做份数",
                                         "分配（堂食 / A / B）", "预计售罄"], rows, num_cols=(1, 2, 4)))]
    cur = {d["dish_id"]: d["current"] for d in result["dishes"]}
    sections.append(("delivery_a 动作（店长确认并经人工批准后执行）", C.html_table(
        ["菜品", "当前", "目标"], [[f"{a['dish_id']} {names.get(a['dish_id'], '')}", _status_text(cur[a["dish_id"]]),
                                   _status_text((a["target_status"], a["limit_qty"]))] for a in result["actions"]])))
    sections.append(("delivery_b 手动操作提醒（只读渠道）", C.html_table(
        ["菜品", "建议"], [[f"{r['dish_id']} {names.get(r['dish_id'], '')}",
                            _status_text((r["target_status"], r["limit_qty"]))] for r in result["reminders"]])))
    sections.append(("堂食告知", C.html_table(
        ["菜品", "告知"], [[f"{n['dish_id']} {names.get(n['dish_id'], '')}",
                            "恢复正常供应" if n["makeable"] is None else f"本时段可做 {n['makeable']} 份"]
                           for n in result["notices"]])))
    if overdue:
        sections.append(("逾期在途（到货前不计入）", C.html_table(
            ["批次", "原料", "数量", "承诺到货"], [[l["lot_id"], l["ingredient_id"], l["qty"], l["eta"]] for l in overdue])))
    sub = (f"评估 {data['date']} {seg_name[data['segment']]}｜时点 {data['as_of']}｜预测来源 "
           f"{'已确认的要货预测' if data['source'] == 'record' else '无调整口径重算'}｜参数版本 {data['params_version']}")
    return C.render_html(f"沽清联动卡片 {data['date']} {seg_name[data['segment']]}", sub, sections)


def preview_item(action: Row) -> Row:
    """preview_dish_status 的 items 条目：只有 limited 带 limit_qty（连接器模式要求 limit_qty 为 ≥ 1 的整数）。"""
    item = {"dish_id": action["dish_id"], "target_status": action["target_status"]}
    if action["target_status"] == "limited":
        item["limit_qty"] = action["limit_qty"]
    return item


def overdue_summary(overdue: Sequence[Row], ingredients: Dict[str, Row]) -> Dict[str, List[Any]]:
    """逾期在途按原料聚合：{原料编号: [批次数, 带单位的合计量, 最早承诺到货时刻]}（条数以原料数为上限）。"""
    out: Dict[str, List[Any]] = {}
    for l in sorted(overdue, key=lambda x: (x["ingredient_id"], x["eta"])):
        n, qty, eta = out.get(l["ingredient_id"], [0, 0.0, l["eta"]])
        out[l["ingredient_id"]] = [n + 1, qty + float(l["qty"]), min(eta, l["eta"])]
    return {i: [n, C.fmt_qty(q, ingredients[i]["unit"]), eta] for i, (n, q, eta) in out.items()}


def _r(x: float, nd: int = 1) -> float:
    return round(x + 0.0, nd)


# ---------- 命令行 ----------

def build_parser() -> C.ArgParser:
    p = C.ArgParser(prog="guard.py", description=__doc__)
    p.add_argument("--stock-override", action="append", default=[], metavar="ID=QTY", help="口头实盘，可重复")
    return p


def main(argv: Optional[List[str]] = None) -> Row:
    args = build_parser().parse_args(argv)
    ds = DataSource(connect())
    params, version = C.load_params()
    master = C.load_master(ds)
    checks = C.Checks()
    C.unit_checks(master, checks)
    overrides = C.parse_stock_override(args.stock_override, master["ingredients"])
    day, seg = segment_at(ds.as_of)
    lots = C.apply_stock_override(ds.lots(), overrides, master["ingredients"], ds.as_of)
    available, overdue = available_stock(lots, day, seg, ds.as_of)
    record = F.load_record(day, list(master["dishes"]))
    if record:
        source, cells = "record", [c for c in record["forecast"] if c["segment"] == seg]
    else:
        source = "recomputed"
        cells = F.forecast_from_source(ds, day, segments=[seg], params=params, dish_ids=list(master["dishes"]))
    window, frac = evaluation_window(ds.as_of, day, seg)
    R: Dict[Tuple[str, str], float] = {}
    for c in cells:
        if c["dish_id"] in master["dishes"]:
            R[(c["dish_id"], c["channel"])] = R.get((c["dish_id"], c["channel"]), 0.0) + float(c["forecast"]) * frac
    current = {r["dish_id"]: (r["status"], r["limit_qty"]) for r in ds.dish_status() if r["channel"] == "delivery_a"}
    result = assess(R, available, master["recipes"], current, params, segment_window=window)
    check_assessment(result, checks)
    checks.raise_if_failed()
    data: Row = {"as_of": ds.as_of, "date": day, "segment": seg, "window": list(window), "params_version": version,
                 "source": source}
    data["overrides"] = {i: C.fmt_qty(q, master["ingredients"][i]["unit"]) for i, q in overrides.items()}
    data["overdue"] = overdue_summary(overdue, master["ingredients"])
    data["short"] = {i: [round(v["avail"]), round(v["need"])]
                     for i, v in sorted(result["ingredients"].items()) if not v["restorable"]}
    data["dishes"] = [{"id": d["dish_id"], "R": _r(d["demand"]), "cov": _r(d["coverage"], 3), "lim": d["limiting"],
                       "P": d["makeable"],
                       "alloc": None if not d["alloc"] else [d["alloc"][c] for c in C.CHANNELS],
                       "out": d["sellout_at"]}
                      for d in result["dishes"] if d["action"] or d["coverage"] < 1]
    data["actions"] = [preview_item(a) for a in result["actions"]]
    data["reminders"] = {a["dish_id"]: _status_text((a["target_status"], a["limit_qty"])) for a in result["reminders"]}
    data["notices"] = {n["dish_id"]: "on_sale" if n["makeable"] is None else n["makeable"] for n in result["notices"]}
    data["card"] = None
    if not result["actions"]:
        return C.fit_summary(data, ("short", "dishes"))
    names = {d: v["name"] for d, v in master["dishes"].items()}
    page = render_card(data, result, names, overdue)
    path = C.exports_dir() / f"guard_{day}_{seg}.html"
    data["card"] = C.display_path(path)
    C.fit_summary(data, ("short", "dishes"))  # 先确认摘要合规，再写卡片
    C.write_html(path, page)
    return data


if __name__ == "__main__":
    raise SystemExit(C.run_cli(main))
