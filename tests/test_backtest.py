"""回测相关测试（第一关）。

- 合成数据生成器：同种子可复现、需求公式、输出符合《方案设计》第 6 章。
- 第三关仿真规则（文件末尾）：被动沽清、限量、FIFO 与报废、到货延误、按比例出品、基线要货、S1 存档管道，
  以及防泄漏、与技能同一份代码、同种子可复现、报告合规。
"""

import copy
import csv
import json
import math
import os
import random
import re
import statistics
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
GENERATOR = ROOT / "data" / "generator"
CONFIG = GENERATOR / "config.json"
GEN_FILES = ["sales.csv", "promotions.csv", "calendar.csv", "lots_init.csv", "notes.csv", "events.csv"]
HISTORY = ("2026-10-12", "2026-11-08")
EVAL = ("2026-11-09", "2026-11-22")
DELIVERY = {"delivery_a", "delivery_b"}


def run_generator(seed: int, out: Path, hashseed: int) -> None:
    env = {**os.environ, "PYTHONHASHSEED": str(hashseed)}
    subprocess.run(
        [sys.executable, "-m", "data.generator", "--seed", str(seed), "--out", str(out)],
        cwd=ROOT, env=env, check=True, capture_output=True, timeout=120,
    )


def read_csv(path: Path) -> list[dict]:
    with path.open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def days(start: str, end: str) -> list[str]:
    d0, d1 = date.fromisoformat(start), date.fromisoformat(end)
    return [(d0 + timedelta(n)).isoformat() for n in range((d1 - d0).days + 1)]


def shift(d: str, n: int) -> str:
    return (date.fromisoformat(d) + timedelta(n)).isoformat()


@pytest.fixture(scope="module")
def seed42(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("seed42a")
    run_generator(42, out, hashseed=1)
    return out


@pytest.fixture(scope="module")
def events(seed42) -> list[dict]:
    return read_csv(seed42 / "events.csv")


# ---------- 可复现 ----------

def test_same_seed_is_byte_identical(seed42, tmp_path):
    """不同进程、不同哈希随机化下，同种子输出逐字节一致。"""
    run_generator(42, tmp_path, hashseed=2)
    for name in GEN_FILES:
        assert (seed42 / name).read_bytes() == (tmp_path / name).read_bytes(), f"{name} 两次生成不一致"


def test_different_seeds_differ(seed42, tmp_path):
    run_generator(43, tmp_path, hashseed=1)
    assert (seed42 / "sales.csv").read_bytes() != (tmp_path / "sales.csv").read_bytes()


def test_generator_code_has_no_date_special_cases():
    """日期只出现在 config.json；代码里出现日期字面量即视为演示特判。"""
    for py in GENERATOR.glob("*.py"):
        assert not re.search(r"20\d\d-\d\d-\d\d", py.read_text(encoding="utf-8")), f"{py.name} 含日期字面量"


# ---------- 主数据与需求公式 ----------

def test_config_matches_design_5_1():
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    recipes = {d["dish_id"]: (d["share"], d["recipe"]) for d in cfg["dishes"]}
    assert recipes == {
        "D01": (0.18, {"I01": 150, "I06": 30, "I07": 30}),
        "D02": (0.12, {"I01": 120, "I07": 40}),
        "D03": (0.10, {"I01": 130, "I06": 50}),
        "D04": (0.12, {"I02": 110, "I07": 60}),
        "D05": (0.14, {"I03": 140, "I06": 20, "I09": 1}),
        "D06": (0.10, {"I05": 200, "I03": 40}),
        "D07": (0.14, {"I08": 150, "I09": 2}),
        "D08": (0.10, {"I04": 150, "I10": 80}),
    }
    for d in cfg["dishes"]:
        assert 12 <= d["margin_dine_in"] <= 16
    terms = {i["ingredient_id"]: (i["shelf_life_days"], i["source"], i["pack_size"], i["moq_packs"],
                                  i["safety_stock_days"], i["unit"]) for i in cfg["ingredients"]}
    assert terms == {
        "I01": (3, "dc", 2000, 1, 0.3, "g"),
        "I02": (3, "dc", 2000, 1, 0.3, "g"),
        "I03": (3, "dc", 2000, 1, 0.3, "g"),
        "I04": (2, "direct", 2000, 4, 0, "g"),
        "I05": (2, "direct", 2000, 5, 0, "g"),
        "I06": (4, "dc", 1000, 1, 0.3, "g"),
        "I07": (4, "dc", 2000, 1, 0.3, "g"),
        "I08": (4, "dc", 2500, 1, 0.3, "g"),
        "I09": (10, "dc", 30, 1, 0.5, "pcs"),
        "I10": (2, "direct", 2000, 3, 0, "g"),
    }
    assert all(i["unit_cost"] > 0 and i["supplier"] for i in cfg["ingredients"])


def test_base_lambda_formula():
    """λ 的结构部分 = 日均 × 菜品占比 × 渠道占比 × 时段占比 × 星期系数（事件乘数与日噪声另乘）。"""
    from data.generator import base_lambda, load_config

    cfg = load_config()
    wed, sat = "2026-11-18", "2026-11-21"
    assert base_lambda(cfg, wed, "lunch", "D01", "delivery_a") == pytest.approx(400 * 0.18 * 0.45 * 0.55)
    assert base_lambda(cfg, sat, "lunch", "D01", "delivery_a") == pytest.approx(400 * 0.18 * 0.45 * 0.55 * 0.8)
    assert base_lambda(cfg, sat, "lunch", "D01", "dine_in") == pytest.approx(400 * 0.18 * 0.30 * 0.55)
    assert base_lambda(cfg, sat, "dinner", "D07", "dine_in") == pytest.approx(400 * 0.14 * 0.30 * 0.45 * 1.15)
    assert base_lambda(cfg, sat, "dinner", "D07", "delivery_b") == pytest.approx(400 * 0.14 * 0.25 * 0.45)


# ---------- 输出符合第 6 章 ----------

def test_sales_cover_both_periods_without_truncation(seed42):
    rows = read_csv(seed42 / "sales.csv")
    all_days = days(HISTORY[0], EVAL[1])
    assert sorted({r["date"] for r in rows}) == all_days
    assert len(rows) == len(all_days) * 2 * 8 * 3
    assert all(r["lost"] == "0" and r["cancelled"] == "0" for r in rows), "生成器只给需求，不截尾"
    hist = [int(r["sold"]) for r in rows if r["date"] <= HISTORY[1]]
    assert 340 <= sum(hist) / 28 <= 460, "日均约 400 份"


def test_promotions_weekly_published_three_days_ahead(seed42, events):
    promos = read_csv(seed42 / "promotions.csv")
    starts = sorted(p["start_date"] for p in promos)
    weeks = [days(shift(HISTORY[0], 7 * w), shift(HISTORY[0], 7 * w + 6)) for w in range(6)]
    assert [sum(s in wk for s in starts) for wk in weeks] == [1] * 6, "每周 1 次，历史期和评测期都有"
    by_id = {p["promo_id"]: p for p in promos}
    for p in promos:
        assert p["channel"] == "delivery_a" and p["type"] in {"full_reduction", "dish_discount"}
        assert p["published_at"] == f"{shift(p['start_date'], -3)} 10:00"
        assert set(p["dish_ids"].split(";")) <= {f"D0{n}" for n in range(1, 9)}
        assert p["end_date"] == p["start_date"] and 1 <= len(p["dish_ids"].split(";")) <= 2, "持续 1 天、1–2 道菜"
    rows = [e for e in events if e["kind"] == "promotion"]
    assert {e["ref"] for e in rows} == set(by_id)
    for e in rows:
        assert 1.4 <= float(e["multiplier"]) <= 1.9
        assert e["channels"] == "delivery_a" and e["dishes"] == by_id[e["ref"]]["dish_ids"]


def test_rain_events_match_calendar(seed42, events):
    cal = read_csv(seed42 / "calendar.csv")
    assert [c["date"] for c in cal] == days(HISTORY[0], EVAL[1])
    rainy = {c["date"] for c in cal if c["rain_actual"] == "1"}
    misses = sum(c["rain_forecast"] != c["rain_actual"] for c in cal)
    assert 0.05 <= misses / len(cal) <= 0.4, "预报以 80% 概率等于实况，应有少量误报漏报"
    rows = [e for e in events if e["kind"] == "rain"]
    assert {e["date"] for e in rows} == rainy
    for d in rainy:
        effects = {e["channels"]: float(e["multiplier"]) for e in rows if e["date"] == d}
        assert set(effects) == {"delivery_a;delivery_b", "dine_in"}
        assert 1.25 <= effects["delivery_a;delivery_b"] <= 1.35 and effects["dine_in"] == 0.7


def test_delays_and_shocks_only_in_eval_period(events):
    eval_days = set(days(*EVAL))
    delays = [e for e in events if e["kind"] == "delivery_delay"]
    assert len(delays) == 2 and len({e["date"] for e in delays}) == 2
    for e in delays:
        assert e["date"] in eval_days and e["delayed_to"] == f"{e['date']} 14:30"
        assert re.fullmatch(r"I(0[1-9]|10)", e["ingredient_id"])
    shocks = [e for e in events if e["kind"] == "demand_shock"]
    assert len(shocks) == 3 and len({e["date"] for e in shocks}) == 3
    for e in shocks:
        m = float(e["multiplier"])
        assert e["date"] in eval_days and e["channels"] == "delivery_a;delivery_b" and e["dishes"] == "all"
        assert e["segments"] in {"lunch", "dinner"}
        assert 1.5 <= m <= 2.0 or 0.6 <= m <= 0.7


def test_notes_categories_and_truth_labels(seed42, events):
    notes = read_csv(seed42 / "notes.csv")
    decision_days = set(days(shift(EVAL[0], -1), shift(EVAL[1], -1)))
    assert len({n["date"] for n in notes}) == len(notes), "每天至多一条"
    for n in notes:
        assert n["date"] in decision_days and n["written_at"] == f"{n['date']} 21:00" and n["text"]
    labels = {e["note_id"]: e for e in events if e["kind"] == "note"}
    assert set(labels) == {n["note_id"] for n in notes}
    shocks = {e["event_id"]: e for e in events if e["kind"] == "demand_shock"}
    shock_days = {e["date"] for e in shocks.values()}
    counts: dict[str, int] = {}
    for n in notes:
        lab = labels[n["note_id"]]
        counts[lab["note_category"]] = counts.get(lab["note_category"], 0) + 1
        assert lab["date"] == shift(n["date"], 1), "标注日期是备注指向的次日"
        if lab["note_category"] == "accurate":
            shock = shocks[lab["ref"]]
            assert shock["date"] == lab["date"] and shock["note_id"] == n["note_id"]
        else:
            assert lab["date"] not in shock_days, "非准确备注不落在有突发需求的日子"
    announced = sum(1 for e in shocks.values() if e["note_id"])
    assert counts.get("accurate", 0) == announced
    assert {k: v for k, v in counts.items() if k != "accurate"} == {
        "false_report": 2, "subjective": 2, "irrelevant": 1, "out_of_bound": 1}


def test_lots_init_is_eval_start_stock(seed42):
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    shelf = {i["ingredient_id"]: i["shelf_life_days"] for i in cfg["ingredients"]}
    use = {i: 0.0 for i in shelf}
    for d in cfg["dishes"]:
        for i, q in d["recipe"].items():
            use[i] += 400 * d["share"] * q
    lots = read_csv(seed42 / "lots_init.csv")
    assert sorted(lot["ingredient_id"] for lot in lots) == sorted(shelf)
    for lot in lots:
        assert 0.3 * use[lot["ingredient_id"]] - 1 <= float(lot["qty"]) <= 0.7 * use[lot["ingredient_id"]] + 1
        assert lot["state"] == "on_hand" and lot["received_at"] == "2026-11-08 08:00" and float(lot["qty"]) > 0
        assert lot["expiry_date"] == shift("2026-11-08", shelf[lot["ingredient_id"]] - 1), "最后可用日 = 入库日 + 保质期 − 1"


# ---------- 第二关微基准（F1 冻结） ----------

def test_notes_bench_is_well_formed():
    bench = json.loads((ROOT / "evals" / "cases" / "notes_bench.json").read_text(encoding="utf-8"))
    items = bench["items"]
    assert 16 <= len(items) <= 20 and len({i["id"] for i in items}) == len(items)
    cats = {i["label"]["category"] for i in items}
    assert cats == {"objective", "subjective", "irrelevant", "out_of_bound"}
    for i in items:
        lab = i["label"]
        assert lab["direction"] in {"up", "down", "none"} and i["source"] in {"template", "paraphrase"}
        assert set(lab["channels"]) <= {"dine_in", "delivery_a", "delivery_b"}
        assert set(lab["segments"]) <= {"lunch", "dinner"}
        noise = lab["category"] in {"subjective", "irrelevant"}
        assert noise == (lab["direction"] == "none"), i["id"]
        assert noise == (not lab["channels"] and not lab["segments"]), i["id"]
        assert lab["out_of_bound"] == (lab["category"] == "out_of_bound"), i["id"]


# ---------- 需求确实按事件乘数和日噪声生成 ----------

def reconstruct(out: Path, cfg: dict) -> tuple[dict, dict]:
    """用 events.csv 的乘数重建无噪声的 λ，返回 {格: λ} 与 {格: 影响它的事件类型集合}。"""
    from data.generator import base_lambda

    dishes = [d["dish_id"] for d in cfg["dishes"]]
    mult: dict[tuple, float] = {}
    kinds: dict[tuple, set] = {}
    for e in read_csv(out / "events.csv"):
        if e["kind"] not in {"promotion", "rain", "demand_shock"}:
            continue
        m = float(e["multiplier"])
        label = e["kind"] + ("_up" if m > 1 else "_down")
        for seg in e["segments"].split(";"):
            for dish in dishes if e["dishes"] == "all" else e["dishes"].split(";"):
                for ch in e["channels"].split(";"):
                    key = (e["date"], seg, dish, ch)
                    mult[key] = mult.get(key, 1.0) * m
                    kinds.setdefault(key, set()).add(label)
    lam = {}
    for r in read_csv(out / "sales.csv"):
        key = (r["date"], r["segment"], r["dish_id"], r["channel"])
        lam[key] = base_lambda(cfg, *key) * mult.get(key, 1.0)
    return lam, kinds


def test_sales_follow_event_multipliers(tmp_path):
    """日噪声置 0 后，每类事件影响到的格子 Σ销量 / Σλ ≈ 1（容差 3 倍泊松标准差）；乘数没生效会偏离到 1/m。"""
    from data.generator import generate, load_config

    cfg = load_config()
    cfg["demand"]["noise_sigma"] = 0
    out = generate(42, tmp_path / "s0", cfg)
    lam, kinds = reconstruct(out, cfg)
    sold = {(r["date"], r["segment"], r["dish_id"], r["channel"]): int(r["sold"]) for r in read_csv(out / "sales.csv")}
    groups: dict[str, list] = {"none": []}
    for key in lam:
        for label in kinds.get(key, {"none"}):
            groups.setdefault(label, []).append(key)
    assert {"none", "promotion_up", "rain_up", "rain_down", "demand_shock_up", "demand_shock_down"} <= set(groups)
    for label, keys in groups.items():
        total_lam = sum(lam[k] for k in keys)
        ratio = sum(sold[k] for k in keys) / total_lam
        assert abs(ratio - 1) <= 3 / math.sqrt(total_lam), f"{label}: Σ销量/Σλ = {ratio:.3f}"


def test_daily_noise_is_mean_one_and_per_day(seed42):
    from data.generator import daily_noise, load_config

    cfg = load_config()
    draws = daily_noise(cfg, random.Random(0), [str(n) for n in range(40000)])
    assert abs(statistics.fmean(draws.values()) - 1) < 0.0015, "均值校正后期望为 1"
    flat = copy.deepcopy(cfg)
    flat["demand"]["noise_sigma"] = 0
    assert set(daily_noise(flat, random.Random(0), ["a", "b"]).values()) == {1.0}
    # 噪声按天共享时，日合计相对 λ 的离散度约 0.09；按行独立或没有噪声时约 0.05
    lam, _ = reconstruct(seed42, cfg)
    day_sold: dict[str, int] = {}
    day_lam: dict[str, float] = {}
    for r in read_csv(seed42 / "sales.csv"):
        key = (r["date"], r["segment"], r["dish_id"], r["channel"])
        day_sold[r["date"]] = day_sold.get(r["date"], 0) + int(r["sold"])
        day_lam[r["date"]] = day_lam.get(r["date"], 0.0) + lam[key]
    spread = statistics.pstdev(math.log(day_sold[d] / day_lam[d]) for d in day_sold)
    assert spread > 0.07, f"日合计离散度 {spread:.3f}，不像按天共享的噪声"


def test_poisson_handles_large_lambda():
    from data.generator import poisson

    rng = random.Random(1)
    draws = [poisson(rng, 800.0) for _ in range(400)]
    assert abs(statistics.fmean(draws) - 800) < 8 and min(draws) > 0


def test_accurate_notes_match_their_shock(seed42, events):
    """准确预告的时段、方向与所引用的突发需求一致；明确比例取自真实倍数并收进 [0.5, 1.5]。"""
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))["notes"]
    texts = {n["note_id"]: n["text"] for n in read_csv(seed42 / "notes.csv")}
    shocks = {e["event_id"]: e for e in events if e["kind"] == "demand_shock"}
    objective = [e for e in events if e["kind"] == "note" and e["note_category"] in {"accurate", "false_report"}]
    assert objective
    for lab in objective:
        m = float(lab["multiplier"])
        steps = min(5, max(1, math.floor(abs(m - 1) * 10 + 0.5 + 1e-9)))
        group = cfg["objective"]["up" if m > 1 else "down"]
        allowed = {t.format(seg=cfg["segment_words"][lab["segments"]], ratio=cfg["ratio_words"][str(steps)])
                   for t in group["effects"].values()}
        cause, effect = texts[lab["note_id"]].rsplit("，", 1)
        assert effect in allowed and cause in group["causes"], texts[lab["note_id"]]
        assert lab["channels"] == "delivery_a;delivery_b"
        if lab["note_category"] == "accurate":
            shock = shocks[lab["ref"]]
            assert (lab["segments"], lab["multiplier"]) == (shock["segments"], shock["multiplier"])
        else:
            assert 1.5 <= m <= 2.0 or 0.6 <= m <= 0.7, "虚报的假想倍数与真实突发同分布"


# ---------- 第三关仿真规则（M3）：小场景手算 ----------

from evals.backtest import sim  # noqa: E402

D1, D2 = "2026-11-09", "2026-11-10"
KIT_SCRIPTS = ROOT / "kit" / "resto-replenishment-expert" / "scripts"
SEG_RANK = {"lunch": 0, "dinner": 1}


def tiny_master() -> dict:
    """X 用 I1 100 g；Y 用 I1 100 g + I2 50 g。保质期 2 天、无安全库存、1 kg 一包、起订 1 包。"""
    def ing(iid: str) -> dict:
        return {"ingredient_id": iid, "name": iid, "unit": "g", "shelf_life_days": 2, "safety_stock_days": 0.0,
                "unit_cost": 0.01, "source": "dc", "supplier": "测试", "pack_size": 1000.0, "moq_packs": 1}
    dishes = {d: {"dish_id": d, "name": d, "margin_dine_in": 10.0, "margin_delivery_a": 7.0, "margin_delivery_b": 7.0}
              for d in ("X", "Y")}
    return {"dishes": dishes, "recipes": {"X": {"I1": 100.0}, "Y": {"I1": 100.0, "I2": 50.0}},
            "ingredients": {"I1": ing("I1"), "I2": ing("I2")}}


def stock_lot(lot_id: str, iid: str, qty: float, expiry: str, received: str = "2026-11-08 08:00") -> dict:
    return {"lot_id": lot_id, "ingredient_id": iid, "qty": qty, "expiry_date": expiry, "state": "on_hand",
            "eta": received, "received_at": received, "remark": ""}


def tiny_world(demand: dict, lots: list, delays: dict | None = None) -> sim.World:
    return sim.World(tiny_master(), demand, delays or {}, lots, start="2026-11-08 21:30")


def cell(rows: list, day: str, seg: str, dish: str, ch: str) -> tuple[int, int, int]:
    hit = [r for r in rows if (r["date"], r["segment"], r["dish_id"], r["channel"]) == (day, seg, dish, ch)]
    assert len(hit) == 1
    return hit[0]["sold"], hit[0]["lost"], hit[0]["cancelled"]


def limited(dish: str, qty: int) -> dict:
    return {"channel": "delivery_a", "dish_id": dish, "target_status": "limited", "limit_qty": qty}


def status(dish: str, target: str) -> dict:
    return {"channel": "delivery_a", "dish_id": dish, "target_status": target, "limit_qty": None}


def test_passive_stockout_three_cancellations_then_sold_out_until_arrival():
    w = tiny_world({(D1, "lunch", "X", "delivery_a"): 10, (D1, "dinner", "X", "delivery_a"): 4,
                    (D1, "dinner", "X", "dine_in"): 2, (D2, "lunch", "X", "delivery_a"): 3},
                   [stock_lot("A", "I1", 500, D2)])
    w.arrive(f"{D1} 10:00", D1)
    w.serve(D1, "lunch")
    assert cell(w.sales, D1, "lunch", "X", "delivery_a") == (5, 5, 3)  # 卖 5 份；接着 3 单取消，其余记损失
    assert w.status[("X", "delivery_a")] == ("sold_out", None)
    w.arrive(f"{D1} 17:00", D1)  # 没有到货：保持沽清
    w.serve(D1, "dinner")
    assert cell(w.sales, D1, "dinner", "X", "delivery_a") == (0, 4, 0)  # 沽清期间只记损失，不再取消
    assert cell(w.sales, D1, "dinner", "X", "dine_in") == (0, 2, 0)  # 堂食缺料记损失销量，不计取消
    w.close(D1)
    w.place({"I1": 1000.0}, D2)
    w.arrive(f"{D2} 10:00", D2)  # 到货且够做：恢复在售
    assert w.status[("X", "delivery_a")] == ("on_sale", None) and w.status[("X", "dine_in")] == ("on_sale", None)
    w.serve(D2, "lunch")
    assert cell(w.sales, D2, "lunch", "X", "delivery_a") == (3, 0, 0)
    assert w.episodes == 2


def test_arrival_restores_only_when_dish_can_be_made():
    """到的是别的原料、菜仍做不出：保持沽清；够做一份才恢复。"""
    w = tiny_world({(D1, "lunch", "X", "delivery_a"): 4}, [stock_lot("A", "I1", 100, D2)])
    w.arrive(f"{D1} 10:00", D1)
    w.serve(D1, "lunch")
    assert cell(w.sales, D1, "lunch", "X", "delivery_a") == (1, 3, 3)
    w.place({"I2": 1000.0}, D2)
    w.arrive(f"{D2} 10:00", D2)
    assert w.status[("X", "delivery_a")] == ("sold_out", None)
    w.lots.append(stock_lot("B", "I1", 100, D2, received=f"{D2} 14:30"))
    w.arrive(f"{D2} 17:00", D2)
    assert w.status[("X", "delivery_a")] == ("on_sale", None)


def test_passive_episode_ends_at_segment_close():
    """时段内只来了 1 单做不出：记 1 单取消，时段结束时门店已发现缺料，下个时段沽清、不再取消。"""
    w = tiny_world({(D1, "lunch", "X", "delivery_b"): 3, (D1, "dinner", "X", "delivery_b"): 5},
                   [stock_lot("A", "I1", 200, D2)])
    w.arrive(f"{D1} 10:00", D1)
    w.serve(D1, "lunch")
    assert cell(w.sales, D1, "lunch", "X", "delivery_b") == (2, 1, 1)
    w.serve(D1, "dinner")
    assert cell(w.sales, D1, "dinner", "X", "delivery_b") == (0, 5, 0)


def test_limited_quota_per_segment_and_sold_out_record_lost_sales():
    w = tiny_world({(D1, "lunch", "X", "delivery_a"): 10, (D1, "lunch", "Y", "delivery_a"): 5,
                    (D1, "lunch", "X", "dine_in"): 3, (D1, "dinner", "X", "delivery_a"): 6},
                   [stock_lot("A", "I1", 5000, D2), stock_lot("B", "I2", 5000, D2)])
    w.arrive(f"{D1} 10:00", D1)
    w.apply_guard([limited("X", 4), status("Y", "sold_out")], D1, "lunch")
    w.serve(D1, "lunch")
    assert cell(w.sales, D1, "lunch", "X", "delivery_a") == (4, 6, 0)  # 超出限量：损失销量，不是取消
    assert cell(w.sales, D1, "lunch", "Y", "delivery_a") == (0, 5, 0)
    assert cell(w.sales, D1, "lunch", "X", "dine_in") == (3, 0, 0)
    w.serve(D1, "dinner")  # 状态未变：限量按时段计
    assert cell(w.sales, D1, "dinner", "X", "delivery_a") == (4, 2, 0)


def test_cancelled_orders_count_toward_limit():
    """限量 4、只够做 2 份、来 6 单：卖 2、取消 2（接满限量），其余 2 单平台不接、记损失。"""
    w = tiny_world({(D1, "lunch", "X", "delivery_a"): 6}, [stock_lot("A", "I1", 200, D2)])
    w.arrive(f"{D1} 10:00", D1)
    w.apply_guard([limited("X", 4)], D1, "lunch")
    w.serve(D1, "lunch")
    assert cell(w.sales, D1, "lunch", "X", "delivery_a") == (2, 4, 2)


def test_fifo_consumption_and_expiry_waste_at_close():
    w = tiny_world({(D1, "lunch", "X", "dine_in"): 4, (D2, "lunch", "X", "dine_in"): 2},
                   [stock_lot("NEW", "I1", 500, D2), stock_lot("OLD", "I1", 300, D1)])
    w.arrive(f"{D1} 10:00", D1)
    w.serve(D1, "lunch")  # 先用 OLD 300，再用 NEW 100
    w.close(D1)
    assert w.waste == []
    w.serve(D2, "lunch")  # NEW 剩 400，用 200
    w.close(D2)
    assert w.waste == [{"date": D2, "ingredient_id": "I1", "lot_id": "NEW", "qty": 200.0}]
    assert w.lots == []


def test_proportional_service_when_short():
    """6 份原料、堂食 4 单与外卖 8 单交错到达：先按 1:2 出品，缺料后外卖 3 单取消。"""
    w = tiny_world({(D1, "lunch", "X", "dine_in"): 4, (D1, "lunch", "X", "delivery_a"): 8},
                   [stock_lot("A", "I1", 600, D2)])
    w.arrive(f"{D1} 10:00", D1)
    w.serve(D1, "lunch")
    assert cell(w.sales, D1, "lunch", "X", "delivery_a") == (4, 4, 3)
    assert cell(w.sales, D1, "lunch", "X", "dine_in") == (2, 2, 0)


def test_delayed_arrival_overdue_for_lunch_usable_for_dinner():
    master = tiny_master()
    params = sim.C.merged_params(None)
    w = tiny_world({(D1, "lunch", "X", "dine_in"): 3, (D1, "lunch", "X", "delivery_a"): 5,
                    (D1, "dinner", "X", "delivery_a"): 4},
                   [stock_lot("A", "I1", 200, D1)], delays={(D1, "I1"): f"{D1} 14:30"})
    w.place({"I1": 1000.0}, D1)
    seen = [l for l in w.view("2026-11-08 21:30") if l["lot_id"] == f"L{D1}-I1"]
    assert seen == [{**seen[0], "state": "in_transit", "received_at": None, "overdue": False}]  # 看不到实际到货时刻
    w.arrive(f"{D1} 10:00", D1)
    lunch = [l for l in w.view(f"{D1} 10:00") if l["lot_id"] == f"L{D1}-I1"][0]
    assert lunch["overdue"] and lunch["received_at"] is None
    fc = [{"segment": "lunch", "dish_id": "X", "channel": "delivery_a", "forecast": 10.0}]
    res = sim.guard_decide(w.view(f"{D1} 10:00"), w.delivery_a_status(), master, fc, D1, "lunch", f"{D1} 10:00", params)
    assert res["ingredients"]["I1"]["avail"] == 200  # 逾期在途不计入
    # Y 本时段无需求、与 X 共用 I1：按 5.4 同样沽清（接单会挤占 X 的原料）
    assert res["actions"] == [status("X", "sold_out"), status("Y", "sold_out")]
    w.apply_guard(res["actions"], D1, "lunch")
    w.serve(D1, "lunch")
    assert cell(w.sales, D1, "lunch", "X", "delivery_a") == (0, 5, 0)
    assert cell(w.sales, D1, "lunch", "X", "dine_in") == (2, 1, 0)
    w.arrive(f"{D1} 17:00", D1)  # 14:30 到货：堂食的被动沽清恢复；外卖 A 由沽清联动恢复
    assert w.status[("X", "dine_in")] == ("on_sale", None)
    fc = [{"segment": "dinner", "dish_id": "X", "channel": "delivery_a", "forecast": 4.0}]
    res = sim.guard_decide(w.view(f"{D1} 17:00"), w.delivery_a_status(), master, fc, D1, "dinner", f"{D1} 17:00", params)
    assert res["actions"] == [status("X", "on_sale")]  # Y 缺 I2，一份也做不出，不恢复（5.4）
    w.apply_guard(res["actions"], D1, "dinner")
    w.serve(D1, "dinner")
    assert cell(w.sales, D1, "dinner", "X", "delivery_a") == (4, 0, 0)


def tiny_db(sales: list, now: str):
    from connector import db
    m = tiny_master()
    tables = {"dishes": list(m["dishes"].values()),
              "recipes": [{"dish_id": d, "ingredient_id": i, "qty": q} for d, r in m["recipes"].items() for i, q in r.items()],
              "ingredients": list(m["ingredients"].values()), "sales": sales}
    return db.build_small(tables, {"store_name": "测试店", "now": now, "scene": "test"})


def sale_row(d: str, seg: str, dish: str, ch: str, n: int) -> dict:
    return {"date": d, "segment": seg, "dish_id": dish, "channel": ch, "sold": n, "lost": 0, "cancelled": 0}


def test_baseline_orders_hand_computed():
    """A = 11-09（周一）。B0 目标 = 上周同日 30 份 × 100 g；B1 = 4 周均值 25 份 × 100 g + 0.5 × 近 28 天日均用量。"""
    import datasource as ds_mod
    hist = [("2026-11-02", 10, 20), ("2026-10-26", 6, 14), ("2026-10-19", 8, 12), ("2026-10-12", 12, 18)]
    sales = [sale_row(d, "lunch", "X", "dine_in", a) for d, a, _ in hist]
    sales += [sale_row(d, "lunch", "X", "delivery_a", b) for d, _, b in hist]
    sales.append(sale_row("2026-11-05", "lunch", "X", "dine_in", 30))
    as_of = "2026-11-08 21:30"
    ds = ds_mod.DataSource(tiny_db(sales, as_of), as_of)
    master = sim.C.load_master(ds)
    master["ingredients"]["I1"]["safety_stock_days"] = 0.5
    master["ingredients"]["I2"]["moq_packs"] = 4
    view = [{**stock_lot("U1", "I1", 1200, D1), "overdue": False},
            {**stock_lot("EXP", "I1", 999, "2026-11-08"), "overdue": False},  # 已过期：不计入
            {"lot_id": "T1", "ingredient_id": "I1", "qty": 400, "expiry_date": D2, "state": "in_transit",
             "eta": f"{D1} 08:00", "received_at": None, "overdue": False},
            {"lot_id": "T0", "ingredient_id": "I1", "qty": 1000, "expiry_date": D2, "state": "in_transit",
             "eta": "2026-11-08 08:00", "received_at": None, "overdue": True}]  # 逾期在途：不计入
    b0, cells0 = sim.order_b0(ds, master, view, D1, as_of)
    assert b0 == {"I1": 2000.0, "I2": 0.0}  # 3000 − U 1600 = 1400 → 2 包；I2 无需求不按起订量要货
    assert sum(c["forecast"] for c in cells0) == 30
    b1, cells1 = sim.order_b1(ds, master, view, D1, as_of)
    assert b1 == {"I1": 3000.0, "I2": 0.0}  # 2500 + 0.5 × 13000 / 5 天 = 3800；− 1600 = 2200 → 3 包
    assert sum(c["forecast"] for c in cells1) == 25


def test_simulate_timeline_guard_timing_and_s1_forecast():
    """两天小场景走完整的 simulate：
    D1：期初 1 kg（当天到期）与当晚要的 1 kg 都在；午市 5 单、晚市 5 单用完期初批次，收市零报废（收市在晚市之后）。
    D2：当晚要的 1 kg 延误到 14:30。S0 午市开市时把它判为逾期，可用 1 kg、预测 20 份 → X 限量 10、Y 沽清；
        晚市到货后恢复 X（Y 缺 I2，不恢复）。B1 没有沽清联动：第 11、12 单做不出，记 2 单取消。
    S1：店长备注把 D2 午市外卖减半 → 不再要货；沽清联动用调整后的预测（10 份），不限量。
    """
    history = [sale_row(sim.C.shift_date(D1, -n), "lunch", "X", "delivery_a", 20) for n in range(1, 29)]
    conn = tiny_db(history, f"{D2} 21:30")
    master = sim.C.load_master(sim.DS.DataSource(conn))
    truth = {"days": [D1, D2],
             "demand": {(D1, "lunch", "X", "delivery_a"): 5, (D1, "dinner", "X", "dine_in"): 5,
                        (D2, "lunch", "X", "delivery_a"): 12, (D2, "dinner", "X", "delivery_a"): 4},
             "delays": {(D2, "I1"): f"{D2} 14:30"}, "init_lots": [stock_lot("INIT", "I1", 1000, D1)]}
    s0 = sim.simulate("S0", conn, truth, master)
    assert [(o["date"], o["ingredient_id"], o["qty"]) for o in s0["orders"]] == [(D1, "I1", 1000.0), (D2, "I1", 1000.0)]
    assert [(a["date"], a["segment"], a["dish_id"], a["target_status"], a["limit_qty"]) for a in s0["actions"]] == [
        (D2, "lunch", "X", "limited", 10), (D2, "lunch", "Y", "sold_out", None),
        (D2, "dinner", "X", "on_sale", None)]  # Y 缺 I2，一份也做不出，不恢复
    assert cell(s0["sales"], D2, "lunch", "X", "delivery_a") == (10, 2, 0)
    assert cell(s0["sales"], D2, "dinner", "X", "delivery_a") == (4, 0, 0)
    assert s0["waste"] == [] and s0["ending_stock_amount"] == pytest.approx(6.0)  # 期末剩 600 g × 0.01 元
    b1 = sim.simulate("B1", conn, truth, master)
    assert b1["orders"] == s0["orders"] and b1["actions"] == []
    assert cell(b1["sales"], D2, "lunch", "X", "delivery_a") == (10, 2, 2)
    assert cell(b1["sales"], D2, "dinner", "X", "delivery_a") == (4, 0, 0)  # 到货后被动沽清恢复
    note = {"note_id": "N1", "written_at": f"{D1} 21:00", "target_date": D2, "adjustments": [
        {"dishes": "all", "channels": ["delivery_a"], "segments": ["lunch"], "coef": 0.5, "reason": "中午外卖少一半"}]}
    s1 = sim.simulate("S1", conn, truth, master, archive={D2: note})
    assert [d["status"] for d in s1["s1_days"]] == ["none", "applied"]
    assert [o["date"] for o in s1["orders"]] == [D1]
    assert [a for a in s1["actions"] if (a["date"], a["segment"]) == (D2, "lunch")] == []


def write_archive(directory: Path, items: list[dict], notes_csv: Path | None = None) -> None:
    """notes_csv 给出时，把未列出的备注补成「不调整」，使存档与 notes.csv 一一对应。"""
    if notes_csv is not None:
        listed = {it["note_id"] for it in items}
        items = items + [{"note_id": r["note_id"], "written_at": r["written_at"],
                          "target_date": sim.C.shift_date(r["date"], 1), "adjustments": []}
                         for r in read_csv(notes_csv) if r["note_id"] not in listed]
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "seed_42.json").write_text(json.dumps({"seed": 42, "prompt_version": "test", "items": items},
                                                       ensure_ascii=False), encoding="utf-8")


@pytest.fixture(scope="module")
def synth42(seed42, tmp_path_factory) -> Path:
    """按 data/synthetic/ 的布局放置种子 42（seed_42/）。"""
    import shutil
    root = tmp_path_factory.mktemp("synth")
    shutil.copytree(seed42, root / "seed_42")
    return root


def test_s1_missing_archive_reports_not_generated(synth42, tmp_path):
    r = sim.run_seed(42, synth42 / "seed_42", archive_dir=tmp_path)
    assert r["s1_status"] == "not_generated" and "S1" not in r["groups"]
    assert set(r["groups"]) == {"B0", "B1", "S0", "B1+guard"}


def test_s1_applies_valid_adjustments_and_falls_back_on_rejection(synth42, tmp_path):
    """种子 42 的 N01 写于 11-08 21:00、N04 写于 11-11 21:00。"""
    adj = {"dishes": "all", "channels": ["delivery_a", "delivery_b"], "segments": ["lunch"], "coef": 1.3, "reason": "原话"}
    bad = {**adj, "coef": 0.2, "override": True, "override_reason": "店长坚持", "confirm_text": "模型自己写的确认"}
    write_archive(tmp_path, [
        {"note_id": "N01", "written_at": "2026-11-08 21:00", "target_date": D1, "adjustments": [bad]},
        {"note_id": "N04", "written_at": "2026-11-11 21:00", "target_date": "2026-11-12", "adjustments": [adj]}],
        synth42 / "seed_42" / "notes.csv")
    r = sim.run_seed(42, synth42 / "seed_42", groups=("S0", "S1"), archive_dir=tmp_path)
    status_by_day = {x["date"]: x["status"] for x in r["groups"]["S1"]["s1_days"]}
    assert status_by_day[D1] == "rejected:ADJUST_NEEDS_OVERRIDE"  # 回测里没有店长确认：越界一律被拒
    assert status_by_day["2026-11-12"] == "applied"
    assert {v for k, v in status_by_day.items() if k not in (D1, "2026-11-12")} == {"none"}
    s0 = {(c["date"], c["segment"], c["dish_id"], c["channel"]): c["forecast"] for c in r["groups"]["S0"]["cells"]}
    s1 = {(c["date"], c["segment"], c["dish_id"], c["channel"]): c["forecast"] for c in r["groups"]["S1"]["cells"]}
    for k, v in s1.items():
        scaled = k[0] == "2026-11-12" and k[1] == "lunch" and k[3] != "dine_in"
        assert v == pytest.approx(s0[k] * (1.3 if scaled else 1.0)), k
    first = lambda g: [o for o in r["groups"][g]["orders"] if o["date"] == D1]  # noqa: E731
    assert first("S1") == first("S0")  # 被拒当天退回 S0


def test_s1_archive_must_match_notes(synth42, tmp_path):
    """存档的时刻须为规范格式，并与 notes.csv 双向对账：不能自称更早写成、挪到别的目标日、改写原文或漏掉备注。"""
    notes = synth42 / "seed_42" / "notes.csv"
    good = {"note_id": "N04", "written_at": "2026-11-11 21:00", "target_date": "2026-11-12", "adjustments": []}
    for bad in ({**good, "written_at": " 2026-11-11 21:00"}, {**good, "written_at": "2026-11-11"},
                {**good, "written_at": "2026-11-11 20:00"}, {**good, "target_date": "2026-11-13"},
                {**good, "note_id": "N99"}, {**good, "text": "改写过的原文"}):
        write_archive(tmp_path, [bad], notes)
        with pytest.raises(ValueError):
            sim.load_archive(42, tmp_path, notes)
    write_archive(tmp_path, [good])
    with pytest.raises(ValueError, match="缺少备注"):
        sim.load_archive(42, tmp_path, notes)
    write_archive(tmp_path, [good], notes)
    assert sim.load_archive(42, tmp_path, notes)["2026-11-12"]["note_id"] == "N04"


def _up_to(res: dict, x: str, last_segment: str | None) -> tuple[list, list]:
    """x 日及以前的要货单；沽清动作截至 x 日的 last_segment（None 表示只取 x 日以前）。"""
    cut = (x, SEG_RANK[last_segment]) if last_segment else (x, -1)
    return ([o for o in res["orders"] if o["date"] <= x],
            [a for a in res["actions"] if (a["date"], SEG_RANK[a["segment"]]) <= cut])


@pytest.mark.parametrize("x", ["2026-11-10", "2026-11-15", "2026-11-21"])
def test_decisions_do_not_see_future_truth(synth42, x):
    """毒化三类真值：x 日及以后的库内销量 ×1000、x 日真实需求 ×20、x 日全部原料延误。
    各组 x 日及以前的要货单、开市前已能做出的沽清动作逐项不变；毒化确实改变了结果。"""
    seed_dir = synth42 / "seed_42"
    groups = ("B0", "B1", "S0", "B1+guard")
    conn, master, truth = sim.build_world_inputs(seed_dir)
    base = {g: sim.simulate(g, conn, truth, master) for g in groups}
    demand = {k: v * 20 if k[0] == x else v for k, v in truth["demand"].items()}
    delays = {**truth["delays"], **{(x, i): f"{x} 14:30" for i in master["ingredients"]}}
    hot = {g: sim.simulate(g, conn, {**truth, "demand": demand}, master) for g in groups}
    late = {g: sim.simulate(g, conn, {**truth, "delays": delays}, master) for g in groups}
    conn.execute("UPDATE sales SET sold = sold * 1000 WHERE date >= ?", (x,))  # 只毒化决策方读到的历史，真值不变
    future = {g: sim.simulate(g, conn, truth, master) for g in groups}
    conn.close()
    for g in groups:
        assert _up_to(hot[g], x, "lunch") == _up_to(base[g], x, "lunch"), g
        assert _up_to(future[g], x, "lunch") == _up_to(base[g], x, "lunch"), g
        assert _up_to(late[g], x, None) == _up_to(base[g], x, None), g
        assert [r for r in hot[g]["sales"] if r["date"] == x] != [r for r in base[g]["sales"] if r["date"] == x], g
    assert [o for o in future["B1"]["orders"] if o["date"] > x] != [o for o in base["B1"]["orders"] if o["date"] > x]
    assert [a for a in late["S0"]["actions"] if a["date"] == x] != [a for a in base["S0"]["actions"] if a["date"] == x]


def test_decisions_read_history_at_decision_time(synth42, monkeypatch):
    """决策方每次读历史都按决策时点截断：要货在前一日 21:30，沽清联动在开市时刻；不出现缺省的库内 now。"""
    conn, master, truth = sim.build_world_inputs(synth42 / "seed_42")
    seen: list = []
    real = sim.DS.DataSource

    class Spy(real):
        def __init__(self, conn_, as_of=None):
            seen.append(as_of)
            super().__init__(conn_, as_of)
    monkeypatch.setattr(sim.DS, "DataSource", Spy)
    for g in ("B0", "B1", "S0", "B1+guard"):
        sim.simulate(g, conn, truth, master)
    days = truth["days"]
    allowed = {f"{sim.C.shift_date(d, -1)} 21:30" for d in days} | {f"{d} {t}" for d in days for t in ("10:00", "17:00")}
    assert seen and None not in seen and set(seen) <= allowed
    assert {f"{d} {t}" for d in days for t in ("10:00", "17:00")} <= set(seen)  # 诊断组在开市时刻重算预测


def test_backtest_runs_the_kit_functions(synth42, tmp_path, monkeypatch):
    import forecast
    import guard
    import plan
    import review

    assert (sim.P, sim.G, sim.F, sim.RV) == (plan, guard, forecast, review)
    assert all(Path(m.__file__).parent == KIT_SCRIPTS for m in (plan, guard, forecast, review, sim.DS))
    calls: dict[str, int] = {}

    def counted(name, fn):
        def wrapper(*a, **kw):
            calls[name] = calls.get(name, 0) + 1
            return fn(*a, **kw)
        return wrapper
    targets = [(plan, "order_lines"), (plan, "usable_lots"), (plan, "packs_for"), (guard, "assess"),
               (guard, "available_stock"), (guard, "evaluation_window"), (review, "metrics"),
               (forecast, "forecast_from_source"), (sim.DS, "visible_lot")]
    for mod, name in targets:
        monkeypatch.setattr(mod, name, counted(name, getattr(mod, name)))
    sim.run_seed(42, synth42 / "seed_42", groups=("B1", "S0", "B1+guard"), archive_dir=tmp_path)
    assert {n for _, n in targets} <= {k for k, v in calls.items() if v > 0}, calls


def test_backtest_matches_skill_entry_points(synth42, tmp_path, monkeypatch):
    """把回测每天的可见批次、外卖渠道 A 状态和要货时的预测（S0 的运行记录）喂给技能入口 plan.main、guard.main：
    14 天要货单和 56 个时段的沽清动作与回测逐项一致。"""
    import datasource
    import forecast
    import guard
    import plan
    from connector import db

    seed_dir = synth42 / "seed_42"
    conn, master, truth = sim.build_world_inputs(seed_dir)
    home = tmp_path / "home"
    monkeypatch.setenv("RESTO_HOME", str(home))
    db.build(seed_dir, path=home / "resto.db", now=f"{truth['days'][-1]} 21:30").close()
    state: dict = {}
    real_ds = datasource.DataSource
    monkeypatch.setattr(datasource.DataSource, "lots", lambda self, ingredient_id=None: [dict(l) for l in state["view"]])
    monkeypatch.setattr(datasource.DataSource, "dish_status", lambda self: [
        {"dish_id": d, "channel": "delivery_a", "status": s, "limit_qty": q} for d, (s, q) in state["current"].items()])
    monkeypatch.setattr(guard, "DataSource", lambda conn_, as_of=None: real_ds(conn_, state["as_of"]))
    monkeypatch.setattr(forecast, "load_record", lambda day, ids: state["record"])
    real_order_s, real_decide = sim.order_s, sim.guard_decide
    checked = {"plan": 0, "guard": 0}

    def order_s(ds, master_, view, arrival, as_of, params, adjustments=()):
        order, cells = real_order_s(ds, master_, view, arrival, as_of, params, adjustments)
        state["view"], state["cells"] = view, cells
        out = plan.main(["--as-of", as_of])
        packs = {r[0]: r[3] for r in out["order"]["lines"]}
        assert {i: n * float(master_["ingredients"][i]["pack_size"]) for i, n in packs.items()} == order, arrival
        checked["plan"] += 1
        return order, cells

    def guard_decide(view, current, master_, cells, day, segment, as_of, params):
        res = real_decide(view, current, master_, cells, day, segment, as_of, params)
        state.update(view=view, current=current, as_of=as_of,
                     record={"forecast": state["cells"], "adjustments": []} if state["group"] == "S0" else None)
        out = guard.main([])
        assert (out["date"], out["segment"], out["source"]) == (day, segment, "record" if state["record"] else "recomputed")
        assert out["actions"] == [guard.preview_item(a) for a in res["actions"]], (day, segment)
        checked["guard"] += 1
        return res

    monkeypatch.setattr(sim, "order_s", order_s)
    monkeypatch.setattr(sim, "guard_decide", guard_decide)
    for g in ("S0", "B1+guard"):
        state["group"] = g
        sim.simulate(g, conn, truth, master)
    assert checked == {"plan": 14, "guard": 56}


def test_same_seed_backtest_is_reproducible_and_groups_are_independent(synth42, tmp_path):
    a = sim.run_seed(42, synth42 / "seed_42", archive_dir=tmp_path)
    b = sim.run_seed(42, synth42 / "seed_42", archive_dir=tmp_path)
    keys = ("metrics", "orders", "sales", "waste", "actions")
    for g in a["groups"]:
        assert all(a["groups"][g][k] == b["groups"][g][k] for k in keys), g
    for g in reversed(tuple(a["groups"])):  # 单组独跑、逆序跑，与同批跑逐项相同：组间不共享可变状态
        conn, master, truth = sim.build_world_inputs(synth42 / "seed_42")
        alone = sim.simulate(g, conn, truth, master)
        assert all(alone[k] == a["groups"][g][k] for k in keys), g


def test_eval_modules_do_not_shadow_kit_scripts():
    kit = {p.stem for p in KIT_SCRIPTS.glob("*.py")}
    ours = {p.stem for p in (ROOT / "evals").rglob("*.py")}
    assert {"common", "plan", "guard", "review", "forecast"} <= kit and not kit & ours


# ---------- 评测入口 evals/run.py ----------

def fake_run(costs: dict, cancels: dict | None = None) -> dict:
    groups = {}
    for g, c in costs.items():
        groups[g] = {"metrics": {"composite_cost": {"10": c - 10.0, "25": float(c), "50": c + 25.0},
                                 "waste_amount": 0.0, "lost_margin": 0.0, "wape_dish": None, "wape_ingredient": None,
                                 "cancelled": {"delivery_a": (cancels or {}).get(g, 0), "delivery_b": 0}},
                     "order_amount": 0.0, "ending_stock_amount": 0.0, "sold": 0, "lost": 0, "guard_actions": 0,
                     "stockout_episodes": 0, "s1_days": []}
    return {"s1_status": "generated" if "S1" in costs else "not_generated", "groups": groups}


def test_run_seed_summary_judgements():
    import evals.run as evalrun

    assert evalrun.MAIN == "25"
    s = evalrun.seed_summary(fake_run({"B0": 300, "B1": 200, "S0": 200.004, "B1+guard": 150}))
    chk = s["m3_check"]["25"]
    assert (chk["s0_vs_b0"], chk["s0_vs_b1"], chk["s0_lt_b0"], chk["s0_lt_b1"]) == ("lower", "tie", True, False)
    assert s["contributions"]["forecast"]["25"] == pytest.approx(-50.0, abs=0.01)  # S0 比「B1 + guard」贵 50
    assert s["contributions"]["guard"]["25"] == 50.0  # 「B1 + guard」比 B1 省 50
    assert s["contributions"]["model"] is None and s["pass_line"] is None
    s = evalrun.seed_summary(fake_run({"B0": 300, "B1": 200, "S0": 190, "S1": 180, "B1+guard": 150},
                                      cancels={"S1": 3, "B1": 2}))
    assert s["contributions"]["model"] == {"10": 10.0, "25": 10.0, "50": 10.0}
    assert s["pass_line"] == {"s1_lt_b0": True, "s1_lt_b1": True, "s1_cancel_le_b1": False}
    assert s["m3_check"]["25"]["s0_vs_b1"] == "lower"


def test_run_pytest_counts():
    import evals.run as evalrun

    assert evalrun.pytest_counts("....F\n3 failed, 156 passed, 1 skipped in 2.10s\n") == \
        {"passed": 156, "failed": 3, "error": 0, "skipped": 1}
    assert evalrun.pytest_counts("1 passed, 2 errors in 0.1s") == {"passed": 1, "failed": 0, "error": 2, "skipped": 0}


def test_run_main_exit_codes(synth42, tmp_path, monkeypatch):
    import evals.run as evalrun
    from data.generator import generate

    real = evalrun.build_summary
    monkeypatch.setattr(evalrun, "REPORTS", tmp_path / "reports")
    monkeypatch.setattr(evalrun.sim, "SYNTHETIC", synth42)
    monkeypatch.setattr(evalrun, "build_summary",
                        lambda seeds, l1: real(seeds, l1, archive_dir=tmp_path / "none", synthetic=synth42))
    monkeypatch.setattr(evalrun, "run_l1", lambda: {"ok": False, "passed": 1, "failed": 1, "error": 0, "skipped": 0})
    assert evalrun.main(["--seeds", "42"]) == 1
    assert (tmp_path / "reports" / "report.html").is_file() and (tmp_path / "reports" / "summary.json").is_file()
    monkeypatch.setattr(evalrun, "run_l1", lambda: {"ok": True, "passed": 2, "failed": 0, "error": 0, "skipped": 0})
    assert evalrun.main([]) == 0
    assert evalrun.main(["--seeds", "7"]) == 0  # 缺种子：自动生成后出报告
    ref = generate(7, tmp_path / "ref_7")
    files = sorted(f.name for f in ref.iterdir())
    assert files and files == sorted(f.name for f in (synth42 / "seed_7").iterdir())
    for name in files:  # 与直接运行生成器逐字节一致
        assert (synth42 / "seed_7" / name).read_bytes() == (ref / name).read_bytes(), name
    for bad in ("42,42", "abc"):
        with pytest.raises(SystemExit) as e:
            evalrun.main(["--seeds", bad])
        assert e.value.code == 2


def test_report_renders_footer_assumptions_and_no_local_paths(synth42, tmp_path):
    import evals.run as evalrun

    summary = evalrun.build_summary([42], None, archive_dir=tmp_path, synthetic=synth42)
    page = evalrun.render_report(summary)
    dumped = json.dumps(summary, ensure_ascii=False)
    for text in ("个人作品｜非官方｜合成数据", "需求不截尾", "未生成", "期末库存金额", "持平", "安全库存"):
        assert text in page, text
    assert summary["l2"]["status"] == "not_generated" and summary["l3"]["42"]["pass_line"] is None
    for text in (page, dumped):
        assert not re.search(r"/(Users|home)/[^/]+/", text) and str(ROOT) not in text
