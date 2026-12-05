"""预测纯函数（《方案设计》5.2），无命令行入口；plan、guard、review 和回测共用。

兼容 Python 3.9+，只用标准库。

- 基线 b：样本日 t−7/14/21/28 中可见且有该单元格销售行的日期；常规日 = 该菜当日无活动且实况非雨天。
  常规样本 ≥ 2 个时取其均值，否则取全部样本均值（置信 low，标 data_incomplete）；没有样本时 b = 0。
- F = b × 活动因子（活动菜品的 delivery_a，同日取最大）× 雨天因子（t 的可见预报为雨）× 调整系数。
- 置信：4 个常规样本且 CV ≤ 0.25 → high；≥ 2 个且 CV ≤ 0.5 → medium；其余 low。CV = 样本标准差（n−1）÷ 均值。
  活动或调整作用于该单元格时最高 medium；override 调整作用时为 low。
- 调整被拒的错误码依次为 ADJUST_INVALID、ADJUST_HARD_LIMIT、ADJUST_NEEDS_OVERRIDE、ADJUST_OVERLAP（DataError，退出码 3）。

单元格字段：date、segment、dish_id、channel、baseline、n_samples、n_regular、cv、promo_factor、rain_factor、
adjust_coef、override、forecast、confidence、data_incomplete。
"""

from __future__ import annotations

import json
import math
import statistics
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from common import ADJUST_BOUNDS, CHANNELS, EPS, HARD_BOUNDS, SEGMENT_ORDER, merged_params, read_record, shift_date
from datasource import DataError

Row = Dict[str, Any]
SAMPLE_LAGS = (7, 14, 21, 28)
CONF_RANK = {"low": 0, "medium": 1, "high": 2}


# ---------- 调整参数 ----------

def _is_number(v: Any) -> bool:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return False
    try:
        return math.isfinite(float(v))
    except OverflowError:  # 超大整数
        return False


def _nonempty_str(v: Any) -> bool:
    return isinstance(v, str) and bool(v.strip())


def validate_adjustments(raw: Any, dish_ids: Sequence[str]) -> List[Row]:
    """校验并规范化调整参数（JSON 字符串或列表）。被拒抛 DataError。"""
    if raw is None or raw == "":
        return []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError as e:
            raise DataError("ADJUST_INVALID", f"调整参数不是合法 JSON：{e}") from None
    if not isinstance(raw, list):
        raise DataError("ADJUST_INVALID", "调整参数应为列表")
    known = set(dish_ids)
    items: List[Row] = []
    for n, a in enumerate(raw, 1):
        def bad(msg: str) -> DataError:
            return DataError("ADJUST_INVALID", f"第 {n} 条调整：{msg}")
        if not isinstance(a, dict):
            raise bad("应为对象")
        dishes = a.get("dishes")
        if dishes == "all":
            dish_set = set(known)
        elif isinstance(dishes, list) and dishes and all(isinstance(d, str) for d in dishes):
            unknown = sorted(set(dishes) - known)
            if unknown:
                raise bad(f"未知菜品 {unknown}")
            dish_set = set(dishes)
        else:
            raise bad("dishes 应为 \"all\" 或非空菜品编号列表")
        channels, segments = a.get("channels"), a.get("segments")
        if not (isinstance(channels, list) and channels and all(c in CHANNELS for c in channels)):
            raise bad(f"channels 应为 {list(CHANNELS)} 的非空子集")
        if not (isinstance(segments, list) and segments and all(s in SEGMENT_ORDER for s in segments)):
            raise bad(f"segments 应为 {list(SEGMENT_ORDER)} 的非空子集")
        if not _is_number(a.get("coef")):
            raise bad("coef 应为数值")
        if not _nonempty_str(a.get("reason")):
            raise bad("reason（店长原话）不能为空")
        if "override" in a and not isinstance(a["override"], bool):
            raise bad("override 应为 true/false")
        items.append({"dishes": "all" if dishes == "all" else sorted(dish_set), "channels": list(channels),
                      "segments": list(segments), "coef": float(a["coef"]), "reason": a["reason"].strip(),
                      "override": bool(a.get("override", False)),
                      "override_reason": a.get("override_reason") or "", "confirm_text": a.get("confirm_text") or "",
                      "_scope": (dish_set, set(channels), set(segments))})
    for n, a in enumerate(items, 1):
        if not HARD_BOUNDS[0] <= a["coef"] <= HARD_BOUNDS[1]:
            raise DataError("ADJUST_HARD_LIMIT", f"第 {n} 条调整系数 {a['coef']} 超出硬边界 {list(HARD_BOUNDS)}，不可突破")
    for n, a in enumerate(items, 1):
        if not ADJUST_BOUNDS[0] <= a["coef"] <= ADJUST_BOUNDS[1]:
            ok = a["override"] and _nonempty_str(a["override_reason"]) and _nonempty_str(a["confirm_text"])
            if not ok:
                raise DataError("ADJUST_NEEDS_OVERRIDE",
                                f"第 {n} 条调整系数 {a['coef']} 超出 {list(ADJUST_BOUNDS)}：须店长明确确认后以 override 传入，"
                                "并填写 override_reason 和 confirm_text（店长原话）")
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            (d1, c1, s1), (d2, c2, s2) = items[i]["_scope"], items[j]["_scope"]
            if d1 & d2 and c1 & c2 and s1 & s2:
                raise DataError("ADJUST_OVERLAP", f"第 {i + 1} 条与第 {j + 1} 条调整的作用范围重叠")
    for a in items:
        a.pop("_scope")
        if ADJUST_BOUNDS[0] <= a["coef"] <= ADJUST_BOUNDS[1]:
            a["override"] = False  # override 只对越界系数有意义
    return items


def load_record(target_date: str, dish_ids: Sequence[str]) -> Optional[Row]:
    """读取并校验运行记录（common.read_record）；其中的调整参数按 5.2 重新校验，不合规报 DATA_INVALID。"""
    rec = read_record(target_date, dish_ids)
    if rec is None:
        return None
    try:
        rec["adjustments"] = validate_adjustments(rec["adjustments"], dish_ids)
    except DataError as e:
        raise DataError("DATA_INVALID", f"运行记录 plan_{target_date}.json 的调整参数不合规：{e.message}") from None
    return rec


def adjustment_for(adjustments: Sequence[Row], dish_id: str, channel: str, segment: str) -> Optional[Row]:
    for a in adjustments:
        if (a["dishes"] == "all" or dish_id in a["dishes"]) and channel in a["channels"] and segment in a["segments"]:
            return a
    return None


def public_adjustments(adjustments: Sequence[Row]) -> List[Row]:
    """写入运行记录的调整参数（去掉内部字段）。"""
    keys = ("dishes", "channels", "segments", "coef", "reason", "override", "override_reason", "confirm_text")
    return [{k: a[k] for k in keys if k in a} for a in adjustments]


# ---------- 基线 ----------

def demand_index(sales: Iterable[Row]) -> Dict[Tuple[str, str, str, str], float]:
    """(date, segment, dish_id, channel) → 需求 sold + lost。"""
    return {(r["date"], r["segment"], r["dish_id"], r["channel"]): float(r["sold"]) + float(r["lost"]) for r in sales}


def promo_dishes(promo: Row) -> List[str]:
    """活动菜品列表；兼容库内原始的 ';' 分隔字符串。"""
    ids = promo["dish_ids"]
    return [d for d in ids.split(";") if d] if isinstance(ids, str) else list(ids)


def promo_days(promotions: Iterable[Row]) -> Callable[[str, str], List[str]]:
    """返回 f(date, dish_id) → 当天该菜的活动类型列表。"""
    promos = [(p["start_date"], p["end_date"], p["type"], set(promo_dishes(p))) for p in promotions]

    def types(d: str, dish_id: str) -> List[str]:
        return [t for s, e, t, ids in promos if s <= d <= e and dish_id in ids]
    return types


def rain_actuals(calendar: Iterable[Row]) -> Set[str]:
    return {r["date"] for r in calendar if r.get("rain_actual") == 1}


def baseline(demand: Dict[Tuple[str, str, str, str], float], is_regular: Callable[[str, str], bool],
             target: str, segment: str, dish_id: str, channel: str) -> Row:
    samples = []
    for lag in SAMPLE_LAGS:
        d = shift_date(target, -lag)
        key = (d, segment, dish_id, channel)
        if key in demand:
            samples.append((d, demand[key], is_regular(d, dish_id)))
    regular = [v for _, v, reg in samples if reg]
    incomplete = len(regular) < 2
    used = [v for _, v, _ in samples] if incomplete else regular
    b = statistics.mean(used) if used else 0.0
    cv: Optional[float] = None
    if len(regular) >= 2:
        m = statistics.mean(regular)
        cv = statistics.stdev(regular) / m if m > 0 else 0.0
    if len(regular) == 4 and cv is not None and cv <= 0.25 + EPS:
        conf = "high"
    elif len(regular) >= 2 and cv is not None and cv <= 0.5 + EPS:
        conf = "medium"
    else:
        conf = "low"
    return {"baseline": float(b), "n_samples": len(samples), "n_regular": len(regular), "cv": cv,
            "confidence": conf, "data_incomplete": incomplete, "samples": [d for d, _, _ in samples]}


def regular_day_fn(promotions: Iterable[Row], calendar: Iterable[Row]) -> Callable[[str, str], bool]:
    promo_types = promo_days(promotions)
    rainy = rain_actuals(calendar)
    return lambda d, dish_id: d not in rainy and not promo_types(d, dish_id)


# ---------- 预测 ----------

def forecast_cells(sales: Iterable[Row], calendar: Sequence[Row], promotions: Sequence[Row], dish_ids: Sequence[str],
                   target_date: str, segments: Sequence[str] = SEGMENT_ORDER, adjustments: Sequence[Row] = (),
                   params: Optional[Dict[str, Any]] = None) -> List[Row]:
    """纯函数：输入须已按 as_of 截断（sales、calendar、promotions 都是决策时可见的信息）。"""
    p = merged_params(params)
    calendar, promotions = list(calendar), list(promotions)
    demand = demand_index(sales)
    is_regular = regular_day_fn(promotions, calendar)
    promo_types = promo_days(promotions)
    rain = any(r["date"] == target_date and r.get("rain_forecast") == 1 for r in calendar)
    out = []
    for seg in segments:
        for dish_id in dish_ids:
            types = promo_types(target_date, dish_id)
            promo_f = max(float(p[f"promo_factor.{t}"]) for t in types) if types else 1.0
            for ch in CHANNELS:
                base = baseline(demand, is_regular, target_date, seg, dish_id, ch)
                pf = promo_f if ch == "delivery_a" else 1.0
                rf = float(p["rain_factor.dine_in" if ch == "dine_in" else "rain_factor.delivery"]) if rain else 1.0
                adj = adjustment_for(adjustments, dish_id, ch, seg)
                coef = adj["coef"] if adj else 1.0
                conf = base["confidence"]
                if (types and ch == "delivery_a") or adj:
                    conf = min(conf, "medium", key=CONF_RANK.get)
                if adj and adj["override"]:
                    conf = "low"
                out.append({"date": target_date, "segment": seg, "dish_id": dish_id, "channel": ch,
                            "baseline": base["baseline"], "n_samples": base["n_samples"], "n_regular": base["n_regular"],
                            "cv": base["cv"], "promo_factor": pf, "rain_factor": rf, "adjust_coef": coef,
                            "override": bool(adj and adj["override"]),
                            "forecast": base["baseline"] * pf * rf * coef, "confidence": conf,
                            "data_incomplete": base["data_incomplete"]})
    return out


def forecast_from_source(ds: Any, target_date: str, segments: Sequence[str] = SEGMENT_ORDER,
                         adjustments: Sequence[Row] = (), params: Optional[Dict[str, Any]] = None,
                         dish_ids: Optional[Sequence[str]] = None) -> List[Row]:
    """从 DataSource 按其 as_of 取数后调用 forecast_cells。"""
    start = shift_date(target_date, -max(SAMPLE_LAGS))
    sales = ds.sales(from_date=start, to_date=shift_date(target_date, -1))
    calendar = ds.calendar(from_date=start, to_date=target_date)
    ids = list(dish_ids) if dish_ids is not None else [d["dish_id"] for d in ds.dishes()]
    return forecast_cells(sales, calendar, ds.promotions(), ids, target_date, segments, adjustments, params)


def promotions_on(promotions: Iterable[Row], target_date: str, params: Optional[Dict[str, Any]] = None) -> List[Row]:
    """目标日生效的活动（摘要用）：[{dish_id, types, factor}]。"""
    p = merged_params(params)
    by_dish: Dict[str, List[str]] = {}
    for pr in promotions:
        if pr["start_date"] <= target_date <= pr["end_date"]:
            for d in promo_dishes(pr):
                by_dish.setdefault(d, []).append(pr["type"])
    return [{"dish_id": d, "types": sorted(set(t)), "factor": max(float(p[f"promo_factor.{x}"]) for x in t)}
            for d, t in sorted(by_dish.items())]


def rain_forecast_on(calendar: Iterable[Row], target_date: str) -> Optional[int]:
    for r in calendar:
        if r["date"] == target_date:
            return r.get("rain_forecast")
    return None
