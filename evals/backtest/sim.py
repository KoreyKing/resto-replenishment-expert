"""第三关（L4）：14 天内存回测（《方案设计》第 7 章「第三关规则」与「仿真细则」）。

- 世界（World）持有真值：评测期每天的真实需求、到货延误（events.csv），以及本组自己的库存批次（含真实到货时刻）
  和三渠道菜品状态；负责到货、出品、被动沽清和收市报废。
- 决策只经 DataSource(conn, as_of) 读历史，只看 datasource.visible_lot() 处理过的批次（在途批次不暴露到货时刻，
  过了 eta 的标逾期）和外卖渠道 A 的当前状态；决策函数（order_*、guard_decide）拿不到 World，也拿不到真值，
  动作由 simulate 交给 World 执行。
- 套件计算函数一律经模块属性调用（P.order_lines、G.assess、RV.metrics、F.forecast_from_source），与技能是同一份代码。
"""

from __future__ import annotations

import csv
import json
import sys
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parents[2]
KIT_SCRIPTS = ROOT / "kit" / "resto-replenishment-expert" / "scripts"
for _p in (KIT_SCRIPTS, ROOT):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import common as C  # noqa: E402
import datasource as DS  # noqa: E402
import forecast as F  # noqa: E402
import guard as G  # noqa: E402
import plan as P  # noqa: E402
import review as RV  # noqa: E402
from connector import db  # noqa: E402

Row = dict[str, Any]
GROUPS = ("B0", "B1", "S0", "S1", "B1+guard")
GUARD_GROUPS = frozenset({"S0", "S1", "B1+guard"})
PASSIVE_CANCELS = 3  # 被动沽清：缺料后每个「菜品 × 渠道」先记 3 单缺货取消
ARCHIVE_DIR = ROOT / "evals" / "backtest" / "archive"
SYNTHETIC = ROOT / "data" / "synthetic"


# ---------- 世界：库存、出品、被动沽清、报废 ----------

class World:
    """一个组的仿真世界。lots 中的 received_at 是真实到货时刻，只在世界内部使用。"""

    def __init__(self, master: Row, demand: dict, delays: dict, init_lots: list[Row], start: str):
        self.master = master
        self.recipes: dict[str, dict[str, float]] = master["recipes"]
        self.dishes = sorted(master["dishes"])
        self.demand = demand  # {(date, segment, dish_id, channel): 份数}
        self.delays = delays  # {(到货日, ingredient_id): 实际到货时刻}
        self.lots = [dict(l, qty=float(l["qty"])) for l in init_lots]
        self.status: dict[tuple[str, str], tuple[str, Optional[int]]] = {
            (d, c): ("on_sale", None) for d in self.dishes for c in C.CHANNELS}
        self.passive_out: set[tuple[str, str]] = set()  # 被动沽清中的「菜品 × 渠道」
        self.sales: list[Row] = []
        self.waste: list[Row] = []
        self.orders: list[Row] = []
        self.guard_actions: list[Row] = []
        self.episodes = 0  # 被动沽清次数
        self._checked = start  # 已处理到货的时刻

    # 决策方看到的批次
    def delivery_a_status(self) -> dict[str, tuple[str, Optional[int]]]:
        return {d: self.status[(d, "delivery_a")] for d in self.dishes}

    def view(self, as_of: str) -> list[Row]:
        out = []
        for lot in self.lots:
            v = DS.visible_lot(lot, as_of)
            if v["state"] == "on_hand" and v["qty"] <= C.EPS:
                continue
            out.append(v)
        return out

    def place(self, order: dict[str, float], arrival: str) -> None:
        """T 日 21:30 的要货：eta 为到货日 08:00；有延误事件时实际到货推迟。"""
        eta = f"{arrival} {C.ARRIVAL_TIME}"
        for iid in sorted(order):
            qty = float(order[iid])
            if qty <= C.EPS:
                continue
            ing = self.master["ingredients"][iid]
            self.lots.append({"lot_id": f"L{arrival}-{iid}", "ingredient_id": iid, "qty": qty,
                              "expiry_date": C.shift_date(arrival, int(ing["shelf_life_days"]) - 1),
                              "state": "in_transit", "eta": eta, "received_at": self.delays.get((arrival, iid), eta),
                              "remark": ""})
            self.orders.append({"date": arrival, "ingredient_id": iid, "qty": qty,
                                "amount": qty * float(ing["unit_cost"])})

    def _stock(self, day: str, t: str) -> dict[str, list[Row]]:
        """t 时刻在店、当天可用（到期日不早于 day）的批次，按 FIFO 次序（到期日、批次号）。"""
        out: dict[str, list[Row]] = {}
        for lot in sorted(self.lots, key=lambda l: (l["expiry_date"], l["lot_id"])):
            if lot["received_at"] <= t and lot["expiry_date"] >= day and lot["qty"] > C.EPS:
                out.setdefault(lot["ingredient_id"], []).append(lot)
        return out

    def _makeable(self, dish: str, stock: dict[str, list[Row]]) -> bool:
        return all(sum(l["qty"] for l in stock.get(iid, [])) >= q - C.EPS for iid, q in self.recipes[dish].items())

    def _consume(self, dish: str, stock: dict[str, list[Row]]) -> bool:
        if not self._makeable(dish, stock):
            return False
        for iid, q in self.recipes[dish].items():
            need = q
            for lot in stock[iid]:
                take = min(lot["qty"], need)
                lot["qty"] -= take
                need -= take
                if need <= C.EPS:
                    break
        return True

    def _delist(self, key: tuple[str, str]) -> None:
        self.status[key] = ("sold_out", None)
        self.passive_out.add(key)

    def arrive(self, t: str, day: str) -> None:
        """处理截至 t 的到货；有到货时，被动沽清的菜够做一份即恢复在售。"""
        arrived = any(self._checked < l["received_at"] <= t for l in self.lots)
        self._checked = t
        if arrived and self.passive_out:
            stock = self._stock(day, t)
            for key in sorted(self.passive_out):
                if self._makeable(key[0], stock):
                    self.status[key] = ("on_sale", None)
                    self.passive_out.discard(key)

    def apply_guard(self, actions: list[Row], day: str, segment: str) -> None:
        """自动执行 guard 的 delivery_a 动作（店长确认由第四关检验）。"""
        for a in actions:
            key = (a["dish_id"], a["channel"])
            if a["channel"] != "delivery_a":
                raise ValueError(f"只自动执行 delivery_a 的动作：{a}")
            self.status[key] = (a["target_status"], a["limit_qty"])
            self.passive_out.discard(key)
            self.guard_actions.append({"date": day, "segment": segment, **a})

    def serve(self, day: str, segment: str) -> None:
        """时段内按需求接单：订单在时段内均匀到达，各菜品、渠道交错处理，次序确定。"""
        t = f"{day} {DS.SEGMENTS[segment][0]}"
        stock = self._stock(day, t)
        stream = []
        for d in self.dishes:
            for ci, c in enumerate(C.CHANNELS):
                n = int(self.demand.get((day, segment, d, c), 0))
                stream.extend(((k + 0.5) / n, d, ci) for k in range(n))
        stream.sort()
        tally = {(d, c): [0, 0, 0] for d in self.dishes for c in C.CHANNELS}  # sold, lost, cancelled
        accepted = {k: 0 for k in tally}
        episode: dict[tuple[str, str], int] = {}  # 已缺料、尚未下架：剩余的取消单数
        for _, d, ci in stream:
            c = C.CHANNELS[ci]
            key = (d, c)
            st, lim = self.status[key]
            row = tally[key]
            if st == "sold_out" or (st == "limited" and accepted[key] >= (lim or 0)):
                row[1] += 1  # 沽清或超出限量：平台不接单，记损失销量
                continue
            if key not in episode and self._consume(d, stock):
                row[0] += 1
                accepted[key] += 1
                continue
            if key not in episode:
                episode[key] = PASSIVE_CANCELS
                self.episodes += 1
            accepted[key] += 1  # 平台照常接单，做不出只能取消；堂食记损失销量
            row[1] += 1
            if c in C.DELIVERY:
                row[2] += 1
            episode[key] -= 1
            if episode[key] == 0:
                del episode[key]
                self._delist(key)
        for key in sorted(episode):  # 时段结束时门店已发现缺料：下架到下一次到货
            self._delist(key)
        for (d, c), (sold, lost, cancelled) in tally.items():
            self.sales.append({"date": day, "segment": segment, "dish_id": d, "channel": c,
                               "sold": sold, "lost": lost, "cancelled": cancelled})

    def close(self, day: str) -> None:
        """21:00 收市：到期日不晚于当天的在店批次，剩余量报废。"""
        t = f"{day} {DS.CLOSE_TIME}"
        for lot in self.lots:
            if lot["expiry_date"] <= day and lot["qty"] > C.EPS and lot["received_at"] <= t:
                self.waste.append({"date": day, "ingredient_id": lot["ingredient_id"], "lot_id": lot["lot_id"],
                                   "qty": lot["qty"]})
                lot["qty"] = 0.0
        self.lots = [l for l in self.lots if l["qty"] > C.EPS]


# ---------- 决策：只读 DataSource(as_of) 与可见批次 ----------

def _cells(target: str, dish_ids: list[str], values: dict) -> list[Row]:
    return [{"date": target, "segment": s, "dish_id": d, "channel": c, "forecast": float(values.get((s, d, c), 0.0))}
            for s in C.SEGMENT_ORDER for d in dish_ids for c in C.CHANNELS]


def _history(ds: DS.DataSource, start: str, end: str) -> dict[str, dict]:
    """{date: {(segment, dish_id, channel): sold + lost}}，按 as_of 截断。"""
    out: dict[str, dict] = {}
    for r in ds.sales(from_date=start, to_date=end):
        out.setdefault(r["date"], {})[(r["segment"], r["dish_id"], r["channel"])] = float(r["sold"]) + float(r["lost"])
    return out


def baseline_order(target: dict[str, float], master: Row, view: list[Row], arrival: str, as_of: str) -> dict[str, float]:
    """基线组：要货 = 目标 − U，与 S 组同一套可用量（plan.usable_lots）与取整、条款（plan.packs_for）。"""
    out = {}
    for iid, ing in sorted(master["ingredients"].items()):
        usable, _ = P.usable_lots([l for l in view if l["ingredient_id"] == iid], arrival, as_of)
        net = target.get(iid, 0.0) - sum(float(l["qty"]) for l in usable)
        out[iid] = P.packs_for(net, float(ing["pack_size"]), int(ing["moq_packs"])) * float(ing["pack_size"])
    return out


def order_b0(ds: DS.DataSource, master: Row, view: list[Row], arrival: str, as_of: str) -> tuple[dict, list[Row]]:
    """B0：目标 = 上周同日需求 × 配方，不留安全库存。"""
    last = C.shift_date(arrival, -7)
    cells = _cells(arrival, sorted(master["dishes"]), _history(ds, last, last).get(last, {}))
    return baseline_order(P.gross_demand(cells, master["recipes"]), master, view, arrival, as_of), cells


def order_b1(ds: DS.DataSource, master: Row, view: list[Row], arrival: str, as_of: str) -> tuple[dict, list[Row]]:
    """B1：目标 = 近 4 周同星期需求均值 × 配方 + safety_stock_days × 近 28 天日均用量。"""
    hist = _history(ds, C.shift_date(arrival, -28), C.shift_date(arrival, -1))
    same = [hist[d] for d in (C.shift_date(arrival, -7 * k) for k in (1, 2, 3, 4)) if d in hist]
    keys = {k for h in same for k in h}
    mean = {k: sum(h.get(k, 0.0) for h in same) / len(same) for k in keys}
    cells = _cells(arrival, sorted(master["dishes"]), mean)
    target = P.gross_demand(cells, master["recipes"])
    usage: dict[str, float] = {}
    for day in hist.values():
        for (_, d, _), v in day.items():
            for iid, q in master["recipes"].get(d, {}).items():
                usage[iid] = usage.get(iid, 0.0) + v * q
    for iid, ing in master["ingredients"].items():
        daily = usage.get(iid, 0.0) / len(hist) if hist else 0.0
        target[iid] = target.get(iid, 0.0) + float(ing["safety_stock_days"]) * daily
    return baseline_order(target, master, view, arrival, as_of), cells


def order_s(ds: DS.DataSource, master: Row, view: list[Row], arrival: str, as_of: str, params: Row,
            adjustments: list[Row] = ()) -> tuple[dict, list[Row]]:
    """S 组：与 plan.py 相同的 forecast_from_source → order_lines。"""
    cells = F.forecast_from_source(ds, arrival, adjustments=adjustments, params=params, dish_ids=sorted(master["dishes"]))
    lines = P.order_lines(cells, master, view, arrival, as_of)
    return {l["ingredient_id"]: l["qty"] for l in lines}, cells


def load_archive(seed: int, directory: Path = ARCHIVE_DIR, notes_path: Optional[Path] = None) -> Optional[dict[str, Row]]:
    """第二关存档 seed_<N>.json：{seed, prompt_version, items: [{note_id, written_at, target_date, adjustments}]}。

    缺存档返回 None。时刻与日期须为规范格式，并与该种子 notes.csv 双向对账（备注编号集合相同、written_at 与原文
    一致、target_date = 备注日期 + 1），否则抛 ValueError：存档不能自称更早写成，也不能漏掉或改写备注。
    """
    path = Path(directory) / f"seed_{seed}.json"
    if not path.is_file():
        return None
    notes = {}
    if notes_path is not None:
        with Path(notes_path).open(encoding="utf-8", newline="") as f:
            notes = {r["note_id"]: r for r in csv.DictReader(f)}
    doc = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(doc, dict) or doc.get("seed") != seed or not isinstance(doc.get("items"), list):
        raise ValueError(f"{path.name}：存档格式不符")
    out: dict[str, Row] = {}
    for it in doc["items"]:
        if not (isinstance(it, dict) and isinstance(it.get("note_id"), str) and isinstance(it.get("target_date"), str)
                and isinstance(it.get("written_at"), str) and isinstance(it.get("adjustments"), list)):
            raise ValueError(f"{path.name}：存档条目格式不符")
        try:
            db.check_ts(it["written_at"])
            C.shift_date(it["target_date"], 0)
        except ValueError:
            raise ValueError(f"{path.name}：{it['note_id']} 的时刻或日期格式不符") from None
        if notes_path is not None:
            note = notes.get(it["note_id"])
            if note is None or note["written_at"] != it["written_at"] or \
                    C.shift_date(note["date"], 1) != it["target_date"] or it.get("text", note["text"]) != note["text"]:
                raise ValueError(f"{path.name}：{it['note_id']} 与 notes.csv 对不上")
        if it["target_date"] in out:
            raise ValueError(f"{path.name}：目标日 {it['target_date']} 重复")
        out[it["target_date"]] = it
    if notes_path is not None and {it["note_id"] for it in out.values()} != set(notes):
        missing = sorted(set(notes) - {it["note_id"] for it in out.values()})
        raise ValueError(f"{path.name}：缺少备注 {missing}")
    return out


def s1_adjustments(archive: dict[str, Row], arrival: str, as_of: str, dish_ids: list[str]) -> tuple[list[Row], str]:
    """S1 当天的调整。回测里没有店长确认：去掉存档中的 confirm_text，越界调整因此一律被拒；解析标了「需店长确认」
    的（如把越界诉求截到边界）同样被拒。被拒当天退回 S0。"""
    item = archive.get(arrival)
    if not item or not item["adjustments"] or all(
            isinstance(a, dict) and isinstance(a.get("coef"), (int, float)) and abs(a["coef"] - 1) <= C.EPS
            for a in item["adjustments"]):
        return [], "none"
    if item["written_at"] > as_of:
        return [], "not_visible"
    if item.get("needs_confirmation") is True:
        return [], "rejected:NEEDS_CONFIRMATION"
    raw = [{k: v for k, v in a.items() if k != "confirm_text"} if isinstance(a, dict) else a
           for a in item["adjustments"]]
    try:
        return F.validate_adjustments(raw, dish_ids), "applied"
    except DS.DataError as e:
        return [], f"rejected:{e.code}"


def guard_decide(view: list[Row], current: dict, master: Row, cells: list[Row], day: str, segment: str, as_of: str,
                 params: Row) -> Row:
    """与 guard.py 相同的组合：available_stock → evaluation_window → assess。只看可见批次与外卖渠道 A 的当前状态。"""
    available, _ = G.available_stock(view, day, segment, as_of)
    window, frac = G.evaluation_window(as_of, day, segment)
    R: dict[tuple[str, str], float] = {}
    for c in cells:
        if c["segment"] == segment and c["dish_id"] in master["dishes"]:
            k = (c["dish_id"], c["channel"])
            R[k] = R.get(k, 0.0) + float(c["forecast"]) * frac
    return G.assess(R, available, master["recipes"], current, params, segment_window=window)


# ---------- 运行 ----------

def eval_days(cfg: Optional[Row] = None) -> list[str]:
    start, end = (cfg or db.load_config())["periods"]["eval"]
    out = [start]
    while out[-1] < end:
        out.append(C.shift_date(out[-1], 1))
    return out


def load_truth(conn, seed_dir: Path, days: list[str]) -> Row:
    """世界的真值：评测期每天的真实需求、到货延误、评测期起点库存。只交给 World。"""
    demand = {(d, s, dish, ch): int(sold) + int(lost) for d, s, dish, ch, sold, lost in conn.execute(
        "SELECT date, segment, dish_id, channel, sold, lost FROM sales WHERE date >= ? AND date <= ?",
        (days[0], days[-1]))}
    delays = {}
    with (Path(seed_dir) / "events.csv").open(encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            if r["kind"] == "delivery_delay":
                delays[(r["date"], r["ingredient_id"])] = db.check_ts(r["delayed_to"])
    cur = conn.execute("SELECT * FROM lots ORDER BY lot_id")
    cols = [c[0] for c in cur.description]
    init_lots = [dict(zip(cols, r)) for r in cur.fetchall()]
    return {"days": days, "demand": demand, "delays": delays, "init_lots": init_lots}


def simulate(group: str, conn, truth: Row, master: Row, archive: Optional[dict] = None,
             params: Optional[Row] = None) -> Row:
    """跑一个组的 14 天。参数缺省为 common.DEFAULT_PARAMS（版本 0），不读 params.json。"""
    if group not in GROUPS:
        raise ValueError(f"未知的组 {group}")
    if group == "S1" and archive is None:
        raise ValueError("S1 需要第二关存档")
    p = C.merged_params(params)
    days, dish_ids = truth["days"], sorted(master["dishes"])
    world = World(master, truth["demand"], truth["delays"], truth["init_lots"],
                  start=f"{C.shift_date(days[0], -1)} {C.ORDER_TIME}")
    all_cells: list[Row] = []
    s1_days: list[Row] = []
    for day in days:
        as_of = f"{C.shift_date(day, -1)} {C.ORDER_TIME}"
        ds = DS.DataSource(conn, as_of)
        view = world.view(as_of)
        if group == "B0":
            order, cells = order_b0(ds, master, view, day, as_of)
        elif group in ("B1", "B1+guard"):
            order, cells = order_b1(ds, master, view, day, as_of)
        elif group == "S0":
            order, cells = order_s(ds, master, view, day, as_of, p)
        else:
            adjustments, status = s1_adjustments(archive, day, as_of, dish_ids)
            s1_days.append({"date": day, "status": status})
            order, cells = order_s(ds, master, view, day, as_of, p, adjustments)
        world.place(order, day)
        all_cells.extend(cells)
        for seg in C.SEGMENT_ORDER:
            t = f"{day} {DS.SEGMENTS[seg][0]}"  # 开市时刻
            world.arrive(t, day)
            if group in GUARD_GROUPS:
                if group == "B1+guard":  # 没有运行记录：与 guard.py 一样按无调整口径重算
                    seg_cells = F.forecast_from_source(DS.DataSource(conn, t), day, segments=[seg], params=p,
                                                       dish_ids=dish_ids)
                else:  # 用本组要货时的预测，等同运行记录
                    seg_cells = [c for c in cells if c["segment"] == seg]
                result = guard_decide(world.view(t), world.delivery_a_status(), master, seg_cells, day, seg, t, p)
                world.apply_guard(result["actions"], day, seg)
            world.serve(day, seg)
        world.close(day)
    metrics = RV.metrics(all_cells, world.sales, world.waste, master)
    ingredients = master["ingredients"]
    return {"group": group, "metrics": metrics,
            "order_amount": sum(o["amount"] for o in world.orders),
            "ending_stock_amount": sum(l["qty"] * float(ingredients[l["ingredient_id"]]["unit_cost"]) for l in world.lots),
            "sold": sum(r["sold"] for r in world.sales), "lost": sum(r["lost"] for r in world.sales),
            "guard_actions": len(world.guard_actions), "stockout_episodes": world.episodes, "s1_days": s1_days,
            "orders": world.orders, "sales": world.sales, "waste": world.waste, "cells": all_cells,
            "actions": world.guard_actions}


def build_world_inputs(seed_dir: Path) -> tuple[Any, Row, Row]:
    """(内存库, 主数据, 真值)。库的 now 设在评测期末的要货时点，决策按 as_of 逐日截断读取。"""
    cfg = db.load_config()
    days = eval_days(cfg)
    conn = db.build(seed_dir, now=f"{days[-1]} {C.ORDER_TIME}", cfg=cfg)
    master = C.load_master(DS.DataSource(conn))
    return conn, master, load_truth(conn, seed_dir, days)


def run_seed(seed: int, seed_dir: Optional[Path] = None, groups: tuple[str, ...] = GROUPS,
             archive_dir: Path = ARCHIVE_DIR) -> Row:
    """跑一个种子的各组。缺第二关存档时不跑 S1，s1_status 为 not_generated。"""
    seed_dir = Path(seed_dir) if seed_dir else SYNTHETIC / f"seed_{seed}"
    conn, master, truth = build_world_inputs(seed_dir)
    archive = load_archive(seed, archive_dir, seed_dir / "notes.csv")
    results = {g: simulate(g, conn, truth, master, archive) for g in groups if g != "S1" or archive is not None}
    conn.close()
    return {"seed": seed, "s1_status": "generated" if archive is not None else "not_generated",
            "master": master, "groups": results}
