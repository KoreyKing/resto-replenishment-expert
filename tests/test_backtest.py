"""回测相关测试（第一关）。M1 覆盖合成数据生成器：同种子可复现、需求公式、输出符合《方案设计》第 6 章。

仿真规则的测试在 M3 补充。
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
