"""参数化合成数据生成器（《方案设计》第 6 章）。只用标准库，参数与备注模板全部在 config.json。

输出 6 个 CSV：sales、promotions、calendar、lots_init、notes、events。同一种子逐字节可复现：
每类随机量用独立子随机流（字符串种子经 SHA-512，不受哈希随机化影响），只遍历有序结构，
倍数先取 3 位小数再参与计算。代码里不含任何日期或种子特判，日期只来自 config.json。
"""

from __future__ import annotations

import csv
import json
import math
import random
from datetime import date, timedelta
from pathlib import Path

CONFIG_PATH = Path(__file__).with_name("config.json")
ROOT = Path(__file__).resolve().parents[2]
SEGMENTS = ("lunch", "dinner")

COLUMNS = {
    "sales.csv": ["date", "segment", "dish_id", "channel", "sold", "lost", "cancelled"],
    "promotions.csv": ["promo_id", "type", "channel", "start_date", "end_date", "dish_ids", "published_at"],
    "calendar.csv": ["date", "rain_forecast", "rain_actual"],
    "lots_init.csv": ["lot_id", "ingredient_id", "qty", "expiry_date", "state", "eta", "received_at", "remark"],
    "notes.csv": ["note_id", "date", "written_at", "text"],
    "events.csv": ["event_id", "kind", "date", "segments", "channels", "dishes", "multiplier",
                   "ingredient_id", "delayed_to", "ref", "note_id", "note_category"],
}
KIND_ORDER = {"promotion": 0, "rain": 1, "delivery_delay": 2, "demand_shock": 3, "note": 4}


def load_config(path: Path = CONFIG_PATH) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def day_range(start: str, end: str) -> list[str]:
    d0, d1 = date.fromisoformat(start), date.fromisoformat(end)
    return [(d0 + timedelta(n)).isoformat() for n in range((d1 - d0).days + 1)]


def shift(d: str, n: int) -> str:
    return (date.fromisoformat(d) + timedelta(n)).isoformat()


def r3(x: float) -> float:
    return round(x, 3)


def base_lambda(cfg: dict, d: str, segment: str, dish_id: str, channel: str) -> float:
    """λ 的结构部分：日均 × 菜品占比 × 渠道占比 × 时段占比 × 星期系数。"""
    dem = cfg["demand"]
    share = next(x["share"] for x in cfg["dishes"] if x["dish_id"] == dish_id)
    weekday = 1.0
    if date.fromisoformat(d).weekday() in dem["weekend_weekdays"]:
        weekday = dem["weekend_coef"][segment][channel]
    return dem["daily_mean"] * share * dem["channel_share"][channel] * dem["segment_share"][segment] * weekday


POISSON_CHUNK = 500.0  # exp(-λ) 在 λ ≈ 745 以上下溢；更大的 λ 按泊松可加性拆段抽样


def poisson(rng: random.Random, lam: float) -> int:
    """逆变换抽样：λ ≤ 500 时只消耗一个均匀随机数，保证随机流对齐。"""
    if lam > POISSON_CHUNK:
        n = math.ceil(lam / POISSON_CHUNK)
        return sum(poisson(rng, lam / n) for _ in range(n))
    u = rng.random()
    k, p = 0, math.exp(-lam)
    cdf = p
    while u > cdf and p > 0:
        k += 1
        p *= lam / k
        cdf += p
    return k


# ---------- 事件 ----------

def gen_promotions(cfg: dict, rng: random.Random, all_days: list[str]) -> tuple[list[dict], list[dict]]:
    p = cfg["events"]["promotion"]
    dish_ids = [d["dish_id"] for d in cfg["dishes"]]
    weeks: dict[tuple, list[str]] = {}
    for d in all_days:  # 按自然周（ISO 周，周一起）分组，只取完整的周
        weeks.setdefault(date.fromisoformat(d).isocalendar()[:2], []).append(d)
    promos, effects = [], []
    for week in (w for w in weeks.values() if len(w) == 7):
        for start in sorted(rng.sample(week, p["per_week"])):
            dishes = sorted(rng.sample(dish_ids, rng.randint(*p["dishes_per_promo"])))
            promo = {
                "type": rng.choice(p["types"]),
                "channel": "delivery_a",
                "start_date": start,
                "end_date": shift(start, p["duration_days"] - 1),
                "dish_ids": ";".join(dishes),
                "published_at": f"{shift(start, -p['publish_days_ahead'])} {p['publish_time']}",
            }
            uplift = r3(rng.uniform(*p["uplift"]))
            promos.append(promo)
            for d in day_range(promo["start_date"], promo["end_date"]):
                effects.append({"kind": "promotion", "date": d, "segments": "lunch;dinner",
                                "channels": "delivery_a", "dishes": promo["dish_ids"],
                                "multiplier": uplift, "_promo": promo})
    for n, promo in enumerate(promos, 1):
        promo["promo_id"] = f"P{n:02d}"
    return promos, effects


def gen_rain(cfg: dict, rng: random.Random, all_days: list[str]) -> tuple[list[dict], list[dict]]:
    p = cfg["events"]["rain"]
    calendar, effects = [], []
    for d in all_days:
        actual = rng.random() < p["prob"]
        forecast = actual if rng.random() < p["forecast_accuracy"] else not actual
        uplift = r3(rng.uniform(*p["delivery"]))
        calendar.append({"date": d, "rain_forecast": int(forecast), "rain_actual": int(actual)})
        if actual:
            effects.append({"kind": "rain", "date": d, "segments": "lunch;dinner",
                            "channels": "delivery_a;delivery_b", "dishes": "all", "multiplier": uplift})
            effects.append({"kind": "rain", "date": d, "segments": "lunch;dinner",
                            "channels": "dine_in", "dishes": "all", "multiplier": r3(p["dine_in"])})
    return calendar, effects


def gen_delays(cfg: dict, rng: random.Random, eval_days: list[str]) -> list[dict]:
    p = cfg["events"]["delivery_delay"]
    ingredient_ids = [i["ingredient_id"] for i in cfg["ingredients"]]
    return [{"kind": "delivery_delay", "date": d, "ingredient_id": rng.choice(ingredient_ids),
             "delayed_to": f"{d} {p['delayed_time']}"}
            for d in sorted(rng.sample(eval_days, p["count"]))]


def draw_shock(p: dict, rng: random.Random) -> dict:
    """抽一个突发需求的形态（方向、时段、倍数）；虚报备注也用它，使措辞与真实预告同分布。"""
    up = rng.random() < p["up_prob"]
    return {"direction": "up" if up else "down", "segment": rng.choice(SEGMENTS),
            "multiplier": r3(rng.uniform(*(p["up"] if up else p["down"]))), "channels": ";".join(p["channels"])}


def gen_shocks(cfg: dict, rng: random.Random, eval_days: list[str]) -> list[dict]:
    p = cfg["events"]["demand_shock"]
    shocks = []
    for d in sorted(rng.sample(eval_days, p["count"])):
        shape = draw_shock(p, rng)
        shocks.append({"kind": "demand_shock", "date": d, "segments": shape["segment"],
                       "channels": shape["channels"], "dishes": "all",
                       "multiplier": shape["multiplier"], "_shape": shape,
                       "_announced": rng.random() < p["announce_prob"]})
    return shocks


# ---------- 店长备注 ----------

def ratio_steps(shape: dict) -> int:
    """真实倍数换算为「几成」，收进 [0.5, 1.5]：1–5 成（5 成即一半）。"""
    delta = abs(shape["multiplier"] - 1.0) * 10
    return min(5, max(1, math.floor(round(delta, 6) + 0.5)))


def objective_text(cfg: dict, rng: random.Random, shape: dict, causes: dict) -> str:
    """客观事件备注：原因在同一种子内不重复（用尽后再轮换），强度在三种说法中随机。"""
    n = cfg["notes"]
    group = n["objective"][shape["direction"]]
    pool = causes[shape["direction"]]
    if not pool:
        pool.extend(rng.sample(group["causes"], len(group["causes"])))
    intensity = rng.choice(sorted(group["effects"]))
    effect = group["effects"][intensity].format(
        seg=n["segment_words"][shape["segment"]], ratio=n["ratio_words"][str(ratio_steps(shape))])
    return n["objective"]["pattern"].format(cause=pool.pop(), effect=effect)


def gen_notes(cfg: dict, rng: random.Random, eval_days: list[str], shocks: list[dict]) -> list[dict]:
    n = cfg["notes"]
    shock_days = {s["date"] for s in shocks}
    causes: dict[str, list[str]] = {"up": [], "down": []}
    notes = []
    for s in shocks:
        if s["_announced"]:
            notes.append({"target": s["date"], "category": "accurate", "_shape": s["_shape"],
                          "text": objective_text(cfg, rng, s["_shape"], causes), "_shock": s})
    categories = [c for c, k in n["counts"].items() for _ in range(k)]
    free_days = [d for d in eval_days if d not in shock_days]
    picked = rng.sample(free_days, len(categories))
    pools = {c: rng.sample(n[c], n["counts"][c]) for c in ("subjective", "irrelevant", "out_of_bound")}
    for target, category in zip(picked, categories):
        note = {"target": target, "category": category}
        if category == "false_report":
            note["_shape"] = draw_shock(cfg["events"]["demand_shock"], rng)  # 未发生的假想事件
            note["text"] = objective_text(cfg, rng, note["_shape"], causes)
        else:
            note["text"] = pools[category].pop()
        notes.append(note)
    notes.sort(key=lambda x: x["target"])
    for k, note in enumerate(notes, 1):
        note["note_id"] = f"N{k:02d}"
        if "_shock" in note:
            note["_shock"]["note_id"] = note["note_id"]
    return notes


# ---------- 需求与库存 ----------

def daily_noise(cfg: dict, rng: random.Random, days: list[str]) -> dict[str, float]:
    """日噪声：每天一个，均值为 1 的对数正态 exp(σZ − σ²/2)。"""
    sigma = cfg["demand"]["noise_sigma"]
    return {d: math.exp(sigma * rng.normalvariate(0.0, 1.0) - sigma ** 2 / 2) for d in days}


def gen_sales(cfg: dict, noise: dict[str, float], demand_rng: random.Random,
              all_days: list[str], effects: list[dict]) -> list[dict]:
    multipliers: dict[tuple, float] = {}
    for e in effects:
        dishes = [d["dish_id"] for d in cfg["dishes"]] if e["dishes"] == "all" else e["dishes"].split(";")
        for seg in e["segments"].split(";"):
            for dish in dishes:
                for ch in e["channels"].split(";"):
                    key = (e["date"], seg, dish, ch)
                    multipliers[key] = multipliers.get(key, 1.0) * e["multiplier"]
    rows = []
    for d in all_days:
        for seg in SEGMENTS:
            for dish in cfg["dishes"]:
                for ch in cfg["channels"]:
                    lam = base_lambda(cfg, d, seg, dish["dish_id"], ch) * multipliers.get(
                        (d, seg, dish["dish_id"], ch), 1.0) * noise[d]
                    rows.append({"date": d, "segment": seg, "dish_id": dish["dish_id"], "channel": ch,
                                 "sold": poisson(demand_rng, lam), "lost": 0, "cancelled": 0})
    return rows


def gen_lots_init(cfg: dict, rng: random.Random) -> list[dict]:
    """评测期起点库存：评测期前一天按常规到货时刻入库的一个批次。"""
    p = cfg["lots_init"]
    received = f"{shift(cfg['periods']['eval'][0], -1)} {cfg['store']['arrival_time']}"
    use = {i["ingredient_id"]: 0.0 for i in cfg["ingredients"]}
    for dish in cfg["dishes"]:
        for iid, qty in dish["recipe"].items():
            use[iid] += cfg["demand"]["daily_mean"] * dish["share"] * qty
    lots = []
    for ing in cfg["ingredients"]:
        iid = ing["ingredient_id"]
        lots.append({
            "lot_id": f"INIT-{iid}",
            "ingredient_id": iid,
            "qty": max(1, round(use[iid] * rng.uniform(*p["days_of_use"]))),
            "expiry_date": shift(received[:10], ing["shelf_life_days"] - 1),
            "state": "on_hand",
            "eta": received,
            "received_at": received,
            "remark": "",
        })
    return lots


# ---------- 汇总与输出 ----------

def build_events(effects: list[dict], delays: list[dict], notes: list[dict]) -> list[dict]:
    rows = list(effects) + list(delays)
    for note in notes:
        rows.append({"kind": "note", "date": note["target"], "note_id": note["note_id"],
                     "note_category": note["category"], "_note": note})
    rows.sort(key=lambda e: (e["date"], KIND_ORDER[e["kind"]], e.get("channels", "")))
    for k, e in enumerate(rows, 1):
        e["event_id"] = f"E{k:03d}"
    out = []
    for e in rows:
        row = {c: "" for c in COLUMNS["events.csv"]}
        row.update({k: v for k, v in e.items() if not k.startswith("_") and k in row})
        if e["kind"] == "promotion":
            row["ref"] = e["_promo"]["promo_id"]
        if e["kind"] == "demand_shock":
            row["note_id"] = e.get("note_id", "")
        if e["kind"] == "note" and "_shock" in e["_note"]:
            row["ref"] = e["_note"]["_shock"]["event_id"]
        if e["kind"] == "note" and "_shape" in e["_note"]:  # 客观备注所称的范围与倍数（虚报为假想值）
            shape = e["_note"]["_shape"]
            row.update(segments=shape["segment"], channels=shape["channels"], dishes="all",
                       multiplier=shape["multiplier"])
        if isinstance(row["multiplier"], float):
            row["multiplier"] = f"{row['multiplier']:.3f}"
        out.append(row)
    return out


def write_csv(path: Path, columns: list[str], rows: list[dict]) -> None:
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(columns)
        for r in rows:
            w.writerow(["" if r.get(c) is None else r.get(c) for c in columns])


def generate(seed: int, out_dir: Path | None = None, cfg: dict | None = None) -> Path:
    cfg = cfg or load_config()
    out_dir = Path(out_dir) if out_dir else ROOT / "data" / "synthetic" / f"seed_{seed}"
    stream = lambda name: random.Random(f"{seed}:{name}")  # noqa: E731
    all_days = day_range(cfg["periods"]["history"][0], cfg["periods"]["eval"][1])
    eval_days = day_range(*cfg["periods"]["eval"])

    promos, promo_effects = gen_promotions(cfg, stream("promotion"), all_days)
    calendar, rain_effects = gen_rain(cfg, stream("rain"), all_days)
    delays = gen_delays(cfg, stream("delivery_delay"), eval_days)
    shocks = gen_shocks(cfg, stream("demand_shock"), eval_days)
    notes = gen_notes(cfg, stream("notes"), eval_days, shocks)
    effects = promo_effects + rain_effects + shocks
    sales = gen_sales(cfg, daily_noise(cfg, stream("noise"), all_days), stream("demand"), all_days, effects)
    lots = gen_lots_init(cfg, stream("lots_init"))
    events = build_events(effects, delays, notes)

    written_time = cfg["notes"]["written_time"]
    note_rows = [{"note_id": x["note_id"], "date": shift(x["target"], -1),
                  "written_at": f"{shift(x['target'], -1)} {written_time}", "text": x["text"]} for x in notes]
    out_dir.mkdir(parents=True, exist_ok=True)
    for name, rows in [("sales.csv", sales), ("promotions.csv", promos), ("calendar.csv", calendar),
                       ("lots_init.csv", lots), ("notes.csv", note_rows), ("events.csv", events)]:
        write_csv(out_dir / name, COLUMNS[name], rows)
    return out_dir
