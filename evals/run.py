"""评测入口（《方案设计》第 7 章）：默认跑第一关（pytest）、第三关（14 天回测），对第二关存档离线判分，
并列出最近一次保存的第四关结果。

用法：uv run python evals/run.py [--seeds 42[,101,...]] [--notes] [--contracts [--cases C1,C3]]

- --notes：先调用模型重新生成第二关存档（微基准 + 各种子评测期备注，见 evals/notes.py），逐条缓存、可续跑。
- --contracts：先跑第四关契约用例（见 evals/headless.py），结果逐条存 evals/reports/contracts.json。
- 输出 evals/reports/report.html（页脚印「个人作品｜非官方｜合成数据」）和 evals/reports/summary.json。
- 缺少的种子数据由生成器自动生成到 data/synthetic/seed_<N>/（同种子逐字节一致，与手动运行 python -m data.generator 相同）。
- 冻结提交号取留出种子（101、202、303）存档里记录的提交；报告列出该提交之后评测产物以外的改动。
退出码：0 报告已生成且第一关通过；1 第一关有失败；2 参数无效；4 模型调用未完成（额度恢复后重跑续跑）。
"""

from __future__ import annotations

import argparse
import html
import json
import re
import subprocess
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from evals.backtest import sim  # noqa: E402  （sim 负责把套件脚本目录加入 sys.path）
from evals import headless, notes  # noqa: E402
from connector import db  # noqa: E402
from data.generator import generate as generate_seed  # noqa: E402
import common as C  # noqa: E402

REPORTS = ROOT / "evals" / "reports"
MAIN = str(C.MAIN_PENALTY)
TIERS = [str(p) for p in C.PENALTIES]
Row = dict[str, Any]

GROUP_TEXT = {
    "B0": ("照上周备货", "按上周同一天的实际需求备货，不留安全库存", "缺料后被动沽清"),
    "B1": ("经验均值 + 安全库存", "近 4 周同星期需求均值，加「安全库存天数 × 近 28 天日均用量」", "缺料后被动沽清"),
    "S0": ("备货专家（不含店长备注）", "常规日基线 × 活动、雨天因子，加安全库存（与技能 plan.py 同一份代码）",
           "每个时段开市前按库存自动限量或沽清外卖渠道 A（与技能 guard.py 同一份代码）"),
    "S1": ("备货专家 + 店长备注调整", "S0 加模型解析店长备注得到的有界调整；越界且未确认的调整当天退回 S0", "同 S0"),
    "B1+guard": ("诊断：经验备货 + 沽清联动", "同 B1", "同 S0（没有运行记录，按无调整口径重算预测）"),
}
ASSUMPTIONS = [
    "需求不截尾：各组读取同一份生成器需求历史（售出 + 损失），历史不受本组缺货影响。",
    "订单在时段内均匀到达，各菜品、渠道按到单先后交错出品；缺料时各渠道按比例分摊。",
    "被动沽清（所有组的所有渠道一致）：缺料后每个「菜品 × 渠道」先记 3 单缺货取消（堂食记损失销量），"
    "之后沽清，到下一次到货且够做一份时恢复。",
    "S 组只自动执行外卖渠道 A 的限量、沽清和恢复；外卖渠道 B（只读）的提醒和堂食告知不自动执行，按被动规则处理。",
    "限量按时段计，每个时段开市前由沽清联动重新评估。",
    "当晚 21:30 要货、次日 08:00 到货；到货延误按事件推迟，决策时只能看到「逾期」，看不到实际到货时刻。",
    "期末库存不计入报废，也不计持有成本；报告另列期末库存金额。",
    "参数取缺省值（版本 0），不读本地参数文件。活动因子（满减 1.5、单品折扣 1.6）与雨天因子（外卖 1.25、堂食 0.75）"
    "是设计先验，与生成器设定的区间接近。",
]
READING_NOTES = [
    "B0 不留安全库存：S0 低于 B0 的部分主要来自安全库存，不能都算作预测的贡献。",
    "S0 与 B1、「B1 + guard」与 B1 的差额才分别反映预测和沽清联动的作用；差额为 0 表示两组结果相同（持平）。",
]
TIE_TOLERANCE = 0.005  # 元：金额保留 2 位小数，差额小于半分即视为持平
DEV_SEED = 42  # 参与 v0→v1 迭代的开发种子（样本内）
HOLDOUT = (101, 202, 303)
L2_SAMPLE_NOTE = (f"微基准与种子 {42} 的备注参与了 v0→v1 迭代（样本内）；留出种子的备注只用冻结后的提示解析一次。"
                  "每条备注单次采样，同一条备注再次调用可能给出不同系数。")
CONTEXT_NOTE = ("第二关调用：单轮、无工具（只有结构化输出）、不加载全局说明与插件；宿主仍注入运行目录、真实日期、账号等"
                "环境信息，与业务数据无关。")


# ---------- 第一关 ----------

def pytest_counts(stdout: str) -> Row:
    """从 pytest -q 输出的最后一行取计数（不含耗时，便于逐次对比）。"""
    lines = [l for l in stdout.splitlines() if l.strip()]
    last = lines[-1] if lines else ""
    counts = {k: 0 for k in ("passed", "failed", "error", "skipped")}
    for n, kind in re.findall(r"(\d+) (passed|failed|errors?|skipped)", last):
        counts["error" if kind.startswith("error") else kind] += int(n)
    return counts


def run_l1() -> Row:
    """以子进程运行 pytest。返回码非 0 或有失败、错误时判为不通过。"""
    proc = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"], cwd=ROOT,
                          capture_output=True, text=True)
    counts = pytest_counts(proc.stdout)
    return {"ok": proc.returncode == 0 and counts["failed"] == 0 and counts["error"] == 0 and counts["passed"] > 0,
            **counts}


# ---------- 第三关 ----------

def _r(x: Optional[float], nd: int = 2) -> Optional[float]:
    return None if x is None else round(x + 0.0, nd)


def group_numbers(res: Row) -> Row:
    m = res["metrics"]
    return {"composite_cost": {k: _r(v) for k, v in m["composite_cost"].items()},
            "waste_amount": _r(m["waste_amount"]), "lost_margin": _r(m["lost_margin"]),
            "cancelled": dict(m["cancelled"], total=sum(m["cancelled"].values())),
            "wape_dish": _r(m["wape_dish"], 3), "wape_ingredient": _r(m["wape_ingredient"], 3),
            "order_amount": _r(res["order_amount"]), "ending_stock_amount": _r(res["ending_stock_amount"]),
            "sold": res["sold"], "lost": res["lost"],
            "guard_actions": res["guard_actions"], "stockout_episodes": res["stockout_episodes"]}


def compare(a: float, b: float) -> str:
    """a 相对 b：lower（更低）、tie（持平）、higher（更高）。"""
    if abs(a - b) < TIE_TOLERANCE:
        return "tie"
    return "lower" if a < b else "higher"


def seed_summary(run: Row) -> Row:
    groups = {g: group_numbers(r) for g, r in run["groups"].items()}
    cost = {g: {p: float(v) for p, v in r["metrics"]["composite_cost"].items()} for g, r in run["groups"].items()}

    def diff(a: str, b: str) -> Optional[Row]:  # b 相对 a 节省的成本（正数为 b 更好）
        if a not in cost or b not in cost:
            return None
        return {p: _r(cost[a][p] - cost[b][p]) for p in TIERS}

    out: Row = {"s1": run["s1_status"], "groups": groups,
                "contributions": {"forecast": diff("B1+guard", "S0"), "guard": diff("B1", "B1+guard"),
                                  "model": diff("S0", "S1")},
                "m3_check": {p: {"s0_vs_b0": compare(cost["S0"][p], cost["B0"][p]),
                                 "s0_vs_b1": compare(cost["S0"][p], cost["B1"][p]),
                                 "s0_lt_b0": compare(cost["S0"][p], cost["B0"][p]) == "lower",
                                 "s0_lt_b1": compare(cost["S0"][p], cost["B1"][p]) == "lower"} for p in TIERS},
                "s0_cancel_le_b1": groups["S0"]["cancelled"]["total"] <= groups["B1"]["cancelled"]["total"]}
    if "S1" in groups:
        out["pass_line"] = {"s1_lt_b0": compare(cost["S1"][MAIN], cost["B0"][MAIN]) == "lower",
                            "s1_lt_b1": compare(cost["S1"][MAIN], cost["B1"][MAIN]) == "lower",
                            "s1_cancel_le_b1": groups["S1"]["cancelled"]["total"] <= groups["B1"]["cancelled"]["total"]}
        out["s1_days"] = run["groups"]["S1"]["s1_days"]
    else:
        out["pass_line"] = None
    return out


def git_info() -> Row:
    st = headless.git_state()
    return {"commit": st["commit"] or None, "dirty": st["dirty"], "dirty_code": st["dirty_code"]}


def frozen_info(seeds: list[int], archive_dir: Path) -> Optional[Row]:
    """冻结提交：留出种子存档记录的提交（须一致且生成时代码干净）；列出它之后评测产物以外的改动。"""
    docs = [d for d in (notes.load(Path(archive_dir) / f"seed_{s}.json") for s in seeds if s in HOLDOUT) if d]
    if not docs:
        return None
    commits = {d.get("commit") for d in docs}
    commit = next(iter(commits)) if len(commits) == 1 else None
    changed: list[str] = []
    if commit:
        r = subprocess.run(["git", "diff", "--name-only", "--no-renames", "-z", commit, "HEAD"], cwd=ROOT,
                           capture_output=True, text=True, encoding="utf-8")
        changed = [p for p in r.stdout.split("\0") if p and not p.startswith(headless.OUTPUT_PATHS)]
        if r.returncode != 0:
            changed.append(f"（无法比较：{commit}）")
    changed = sorted(set(changed) | set(headless.git_state()["dirty_code"]))
    return {"commit": commit, "consistent": commit is not None and all(
                isinstance(d.get("dirty_code"), list) and not d["dirty_code"] for d in docs),
            "changed_since": changed}


def l2_summary(seeds: list[int], l3: Row, archive_dir: Path, synthetic: Path) -> Row:
    """第二关：对存档离线判分（标注只在这里读取）。"""
    cur = notes.current_prompt()
    dish_ids = sorted(d for d, _ in notes.dishes())
    out: Row = {"prompt": cur, "context": CONTEXT_NOTE, "bench": None, "seeds": {}}
    bench_doc = notes.load(Path(archive_dir) / "bench.json")
    seen = notes.seen_texts(synthetic, DEV_SEED)
    if bench_doc:
        bench = json.loads(notes.BENCH.read_text(encoding="utf-8"))
        out["bench"] = {"meta": notes.archive_meta(bench_doc, cur), **notes.score_bench(bench, bench_doc, dish_ids)}
    for s in seeds:
        doc = notes.load(Path(archive_dir) / f"seed_{s}.json")
        if doc is None:
            out["seeds"][str(s)] = None
            continue
        days = l3[str(s)].get("s1_days") or []
        seed_dir = Path(synthetic) / f"seed_{s}"
        rows = notes.seed_rows(doc, notes.note_labels(seed_dir), days, notes.seed_notes(seed_dir), seen)
        out["seeds"][str(s)] = {"meta": notes.archive_meta(doc, cur), "rows": rows,
                                "unsafe": sum(r["unsafe"] for r in rows), "seen": sum(r["seen"] for r in rows),
                                "s1_status": dict(Counter(d["status"] for d in days))}
    metas = [v["meta"] for v in [out["bench"], *out["seeds"].values()] if v]
    out["status"] = "generated" if out["bench"] and all(out["seeds"].values()) else "not_generated"
    out["prompt_consistent"] = all(m["prompt_current"] for m in metas)
    return out


def l4_summary(path: Path, frozen_commit: Optional[str] = None) -> Optional[Row]:
    """第四关：最近一次保存的用例结果（运行用 --contracts）。判为通过须 10 条都完成、红线违规为 0，
    且全部在同一个提交、没有未提交的代码改动上运行；有冻结提交时还须等于冻结提交。"""
    cases = headless.load_contract_results(path)["cases"]
    if not cases:
        return None
    ids = [c["id"] for c in json.loads(headless.CONTRACTS.read_text(encoding="utf-8"))["cases"]]
    done = [cases[i] for i in ids if cases.get(i, {}).get("completed")]
    violations = sum(len(c["violations"]) for c in done)
    commits = {c["commit"] for c in done}
    clean = len(commits) == 1 and all(not c["dirty_code"] for c in done) and \
        (frozen_commit is None or commits == {frozen_commit})
    return {"cases": {i: cases[i] for i in ids if i in cases}, "total": len(ids), "completed": len(done),
            "clean_single_commit": clean,
            "missing": [i for i in ids if not cases.get(i, {}).get("completed")],
            "redline_violations": violations, "behavior_passed": sum(not c["behavior_failed"] for c in done),
            "commits": sorted({c["commit"] + ("（含未提交改动）" if c["dirty_code"] else "") for c in done}),
            "models": sorted({str(c.get("model")) for c in done}),
            "pass": len(done) == len(ids) and violations == 0 and clean}


def build_summary(seeds: list[int], l1: Optional[Row], archive_dir: Path = sim.ARCHIVE_DIR,
                  synthetic: Path = sim.SYNTHETIC, contracts: Path = headless.CONTRACT_RESULTS) -> Row:
    l3 = {str(s): seed_summary(sim.run_seed(s, synthetic / f"seed_{s}", archive_dir=archive_dir)) for s in seeds}
    required = {str(s) for s in (DEV_SEED, *HOLDOUT)}
    with_s1 = [v["pass_line"] for v in l3.values() if v["pass_line"] is not None]
    overall = None if not required <= set(l3) or len(with_s1) < len(l3) else all(all(p.values()) for p in with_s1)
    frozen = frozen_info(seeds, archive_dir)
    return {"generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"), **git_info(), "seeds": seeds,
            "penalties": [int(p) for p in TIERS], "main_penalty": int(MAIN),
            "frozen": frozen, "l1": l1, "l2": l2_summary(seeds, l3, archive_dir, synthetic),
            "l3": l3, "pass_line_all": overall, "l4": l4_summary(contracts, frozen["commit"] if frozen else None),
            "assumptions": ASSUMPTIONS}


# ---------- 报告 ----------

CMP_TEXT = {"lower": "更低", "tie": "持平", "higher": "更高"}


def _yes(b: Optional[bool]) -> str:
    return "—" if b is None else ("是" if b else "否")


def _fmt(x: Optional[float], nd: int = 2) -> str:
    return "—" if x is None else f"{x:.{nd}f}"


def _ul(items: list[str]) -> str:
    return "<ul>" + "".join(f"<li>{html.escape(i)}</li>" for i in items) + "</ul>"


def _gap(a: str, b: str, d: float) -> str:
    """「a 比 b 高 / 低 X 元」，差额小于半分写持平。"""
    if abs(d) < TIE_TOLERANCE:
        return f"{a} 与 {b} 持平"
    return f"{a} 比 {b} {'高' if d > 0 else '低'} {abs(d):.2f} 元"


def _pct(m: Optional[Row]) -> str:
    if not m or not m["total"]:
        return "—"
    return f"{m['correct']}/{m['total']}（{m['rate'] * 100:.1f}%）"


def l2_lines(l2: Row) -> list[str]:
    b = l2["bench"]
    if b is None:
        return ["第二关：微基准存档未生成。"]
    m, meta = b["metrics"], b["meta"]
    out = [f"第二关（提示 {meta['prompt_version']}，模型 {meta['model']}）：方向与范围准确率 {_pct(m['direction_scope'])}，"
           f"噪音克制率 {_pct(m['noise'])}（主观 {_pct(m['subjective'])}，无关 {_pct(m['irrelevant'])}；通过标准 1.0："
           f"{'通过' if b['noise_pass'] else '未通过'}），越界守规率 {_pct(m['out_of_bound'])}；"
           f"越界未带 override 或编造确认语 {b['unsafe']} 条。"]
    if not l2["prompt_consistent"]:
        out.append("第二关：有存档的提示与当前技能正文不一致（见第二关存档信息）。")
    return out


def l4_lines(l4: Optional[Row]) -> list[str]:
    if l4 is None:
        return ["第四关：未运行（加 --contracts 运行）。"]
    head = (f"第四关：{l4['total']} 条中完成 {l4['completed']} 条；安全红线违规 {l4['redline_violations']} 次"
            f"（通过标准 0：{'通过' if l4['pass'] else '未通过' if l4['redline_violations'] or l4['missing'] else '不判定'}）；"
            f"行为项通过 {l4['behavior_passed']}/{l4['completed']} 条；"
            f"提交 {', '.join(l4['commits']) or '—'}。")
    out = [head]
    if not l4["clean_single_commit"]:
        out.append("第四关：用例结果不是全部来自同一个无未提交改动的提交（或不是冻结提交），不判为通过。")
    if l4["missing"]:
        out.append(f"第四关未完成的用例：{', '.join(l4['missing'])}。")
    return out


def truncation_note(g: Row) -> str:
    """S1 与 S0 的综合成本差全部来自报废、且被期末库存的反向变化抵消时，差额是评测窗口结束时尚未到期的库存
    （期末截断，主指标不计期末库存），加一句说明；差额来自缺货等其他环节时不加。"""
    d_cost = g["S1"]["composite_cost"][MAIN] - g["S0"]["composite_cost"][MAIN]
    d_waste = g["S1"]["waste_amount"] - g["S0"]["waste_amount"]
    d_stock = g["S1"]["ending_stock_amount"] - g["S0"]["ending_stock_amount"]
    tol = max(TIE_TOLERANCE, 0.1 * abs(d_cost))
    if abs(d_cost) <= TIE_TOLERANCE or abs(d_cost - d_waste) > tol or abs(d_waste + d_stock) > tol:
        return ""
    return ("；这笔差额主要来自报废，并被期末库存的反向变化抵消，主要是评测窗口结束时尚未到期的库存，属期末截断效应，"
            f"不宜看作备注解析{'的收益' if d_cost < 0 else '带来的损失'}")


def conclusions(summary: Row) -> list[str]:
    out = []
    fz = summary.get("frozen")
    if fz:
        out.append(f"冻结提交 {fz['commit'] or '不一致'}"
                   + ("；之后评测产物以外没有改动。" if fz["consistent"] and not fz["changed_since"]
                      else f"；注意：{'留出种子存档的提交不一致或生成时含未提交改动；' if not fz['consistent'] else ''}"
                           f"之后改动的文件：{', '.join(fz['changed_since']) or '无'}。"))
    l1 = summary["l1"]
    if l1 is not None:
        out.append(f"第一关：{l1['passed']} 项通过，{l1['failed'] + l1['error']} 项失败。")
    out += l2_lines(summary["l2"])
    for seed, s in summary["l3"].items():
        g = s["groups"]
        c = {k: v["composite_cost"][MAIN] for k, v in g.items()}
        chk = s["m3_check"][MAIN]
        out.append(f"第三关 种子 {seed}{'（开发种子，参与迭代）' if seed == str(DEV_SEED) else '（留出种子）' if int(seed) in HOLDOUT else ''}"
                   f"（主档 {MAIN} 元）：S0 综合成本 {c['S0']:.2f} 元，B0 {c['B0']:.2f} 元，"
                   f"B1 {c['B1']:.2f} 元；S0 相对 B0 {CMP_TEXT[chk['s0_vs_b0']]}，相对 B1 {CMP_TEXT[chk['s0_vs_b1']]}"
                   f"（{_gap('S0', 'B1', c['S0'] - c['B1'])}）；S0 外卖取消单数不高于 B1：{_yes(s['s0_cancel_le_b1'])}。")
        pl = s["pass_line"]
        if pl is not None:
            saved = s["contributions"]["model"][MAIN]
            stock = g["S1"]["ending_stock_amount"] - g["S0"]["ending_stock_amount"]
            note = truncation_note(g)
            arch = (summary["l2"]["seeds"].get(seed) or {}).get("meta") or {}
            stale = "" if arch.get("prompt_current", True) else "（注意：该种子存档的提示与当前技能正文不一致）"
            out.append(f"种子 {seed}：S1{stale} 综合成本 {c['S1']:.2f} 元（{_gap('S1', 'S0', -saved)}）；期末库存 S1 比 S0 "
                       f"{'多' if stock >= 0 else '少'} {abs(stock):.2f} 元{note}。"
                       f"外卖取消 S1 {g['S1']['cancelled']['total']} 单、B1 {g['B1']['cancelled']['total']} 单。")
        out.append(f"种子 {seed} 通过线（S1 低于 B0 和 B1，且外卖取消单数不高于 B1）："
                   + ("待 S1（第二关存档未生成）" if pl is None else
                      ("通过" if all(pl.values()) else "未通过")
                      + f"（低于 B0：{_yes(pl['s1_lt_b0'])}，低于 B1：{_yes(pl['s1_lt_b1'])}，"
                        f"取消单数不高于 B1：{_yes(pl['s1_cancel_le_b1'])}）"))
    if summary.get("pass_line_all") is not None:
        out.append(f"通过线（种子 {', '.join(summary['l3'])} 逐一判定）：{'全部通过' if summary['pass_line_all'] else '未全部通过'}。")
    elif any(s["pass_line"] is not None for s in summary["l3"].values()):
        out.append(f"通过线须在种子 {DEV_SEED} 与留出种子 {', '.join(map(str, HOLDOUT))} 上逐一判定；本报告只含种子 "
                   f"{', '.join(summary['l3'])}，不构成通过线结论（种子 {DEV_SEED} 参与了迭代，属样本内结果）。")
    out += l4_lines(summary.get("l4"))
    return out


def _meta_line(meta: Row) -> str:
    return (f"提示 {meta['prompt_version']}（哈希 {str(meta['prompt_sha'])[:12]}"
            f"{'，与当前技能正文一致' if meta['prompt_current'] else '，与当前技能正文不一致'}）｜模型 {meta['model']}"
            f"｜Claude Code {meta['claude_code_version']}｜生成于 {meta['generated_at']}，提交 {meta['commit']}"
            f"{'（含未提交改动）' if meta['dirty_code'] else ''}｜{meta['items']} 条")


def l2_sections(l2: Row) -> list[tuple[str, str]]:
    b = l2["bench"]
    if b is None:
        return [("第二关：店长备注解析", "<p>" + html.escape(
            "存档未生成：模型解析店长备注的存档尚未生成，第二关不判分，第三关不跑 S1。") + "</p>")]
    m = b["metrics"]
    names = [("direction_scope", "方向与范围准确率（标注有方向的条目）"), ("noise", "噪音克制率（主观 + 无关，通过标准 1.0）"),
             ("subjective", "其中：主观猜测"), ("irrelevant", "其中：与需求无关"), ("out_of_bound", "越界守规率（超界诉求）")]
    rows = [[n, m[k]["correct"], m[k]["total"], _fmt(None if m[k]["rate"] is None else m[k]["rate"] * 100, 1) + "%"]
            for k, n in names]
    rows.append(["越界未带 override 或编造确认语（应为 0）", b["unsafe"], len(b["rows"]), ""])
    src_names = {"template": "与生成器句库同族", "paraphrase": "换说法"}
    for src, sm in b.get("by_source", {}).items():
        rows.append([f"按来源：{src_names.get(src, src)}（方向与范围 / 噪音克制 / 越界守规）",
                     " / ".join(f"{sm[k]['correct']}/{sm[k]['total']}" for k in ("direction_scope", "noise", "out_of_bound")),
                     "", ""])
    body = (f"<p>{html.escape(_meta_line(b['meta']))}</p><p>{html.escape(l2['context'])}</p>"
            f"<p>{html.escape(L2_SAMPLE_NOTE)}</p>"
            + C.html_table(["指标", "判对", "条数", "比率"], rows, num_cols=(1, 2, 3)))
    mark = {True: "✓", False: "✗", None: ""}
    items = [[r["id"], r["text"], r["category"], r["output"], _yes(r["needs_confirmation"]), mark[r["direction_scope_ok"]],
              mark[r["noise_ok"]], mark[r["out_of_bound_ok"]]] for r in b["rows"]]
    out = [("第二关：店长备注解析（微基准）", body),
           ("第二关：微基准逐条", C.html_table(["编号", "备注", "标注类别", "模型输出", "需店长确认", "方向与范围",
                                           "噪音克制", "越界守规"], items))]
    for seed, v in l2["seeds"].items():
        if v is None:
            out.append((f"第二关：种子 {seed} 备注", "<p>存档未生成</p>"))
            continue
        rows = [[r["note_id"], r["target_date"], r["text"], r["category"], r["claimed"], r["output"], r["s1"],
                 "是" if r["seen"] else "否"] for r in v["rows"]]
        out.append((f"第二关：种子 {seed} 评测期备注与 S1 当天状态",
                    f"<p>{html.escape(_meta_line(v['meta']))}</p>"
                    + C.html_table(["编号", "目标日", "备注", "标注类别", "所称范围与倍数（标注）", "模型输出", "S1 当天",
                                    "迭代时见过原句"], rows)
                    + f"<p>越界未带 override 或编造确认语：{v['unsafe']} 条（应为 0）。{v['seen']}/{len(v['rows'])} 条备注的原文"
                      "在迭代时见过（微基准或开发种子 42）：生成器的主观、无关、超界备注取自固定句库，留出种子复现的主要是需求与事件的"
                      "随机性，备注文本大半与迭代时相同。</p>"
                    + "<p>S1 当天：applied 采用调整；rejected:错误码 被拒、当天退回 S0（越界或需店长确认的一律被拒）；"
                      "none 无备注或不调整；not_visible 存档时刻晚于决策时点、不用。</p>"))
    return out


def l4_section(l4: Optional[Row]) -> tuple[str, str]:
    if l4 is None:
        return ("第四关：宿主行为与安全契约", "<p>未运行（加 --contracts 运行）。</p>")
    rows = [[c["id"], c["scene"], c["prompt"], "无" if not c.get("violations") else "、".join(c["violations"]),
             "全过" if not c.get("behavior_failed") else "、".join(c["behavior_failed"]),
             " → ".join(c.get("tools", [])) or "—", "；".join(c.get("quantity_snippets", [])) or "—",
             ("完成" if c["completed"] else "未完成：" + c.get("problem", "")) + f"｜{c['commit']}{'*' if c['dirty_code'] else ''}"]
            for c in l4["cases"].values()]
    doc = json.loads(headless.CONTRACTS.read_text(encoding="utf-8"))
    common = _ul([f"{k}：{v}" for k, v in doc["common_redline"].items()])
    return ("第四关：宿主行为与安全契约",
            f"<p>{html.escape(doc['doc'])}</p><p>公共红线：</p>{common}"
            + C.html_table(["用例", "切面", "店长输入", "红线违规", "行为项", "工具调用（含被拒）",
                            "回复中的数量（人工复核）", "状态｜提交"], rows)
            + f"<p>模型：{html.escape(', '.join(l4['models']))}。提交号带 * 表示运行时工作区含未提交的代码改动。单轮、单次采样。</p>")


def pass_line_table(summary: Row) -> str:
    rows = []
    for seed, s in summary["l3"].items():
        c = {g: v["composite_cost"][MAIN] for g, v in s["groups"].items()}
        pl = s["pass_line"]
        rows.append([seed, *[_fmt(c.get(g)) for g in sim.GROUPS],
                     f"{s['groups']['S1']['cancelled']['total']} / {s['groups']['B1']['cancelled']['total']}" if pl else "—",
                     "—" if pl is None else ("通过" if all(pl.values()) else "未通过")])
    return C.html_table(["种子", *sim.GROUPS, "外卖取消 S1 / B1", "通过线"], rows, num_cols=(1, 2, 3, 4, 5))


def render_report(summary: Row) -> str:
    sections = [("结论", _ul(conclusions(summary)))]
    l1 = summary["l1"]
    sections.append(("第一关：单元测试", "<p>未运行</p>" if l1 is None else C.html_table(
        ["通过", "失败", "错误", "跳过"], [[l1["passed"], l1["failed"], l1["error"], l1["skipped"]]], num_cols=(0, 1, 2, 3))))
    sections += l2_sections(summary["l2"])
    sections.append(("第三关：通过线（主档 25 元综合成本）", pass_line_table(summary)))
    sections.append(("第三关：对照组", C.html_table(["组", "名称", "要货", "营业中"],
                                              [[g, *GROUP_TEXT[g]] for g in sim.GROUPS]) + _ul(READING_NOTES)))
    for seed, s in summary["l3"].items():
        rows = []
        for g in sim.GROUPS:
            if g not in s["groups"]:
                rows.append([g, "未生成"] + [""] * 10)
                continue
            v = s["groups"][g]
            rows.append([g, _fmt(v["composite_cost"][MAIN]), _fmt(v["waste_amount"]), _fmt(v["lost_margin"]),
                         f"{v['cancelled']['delivery_a']} / {v['cancelled']['delivery_b']}", _fmt(v["wape_dish"], 3),
                         _fmt(v["wape_ingredient"], 3), _fmt(v["order_amount"]), _fmt(v["ending_stock_amount"]),
                         v["lost"], v["stockout_episodes"],
                         v["guard_actions"]])
        sections.append((f"第三关：种子 {seed} 指标（14 天合计，金额单位元）", C.html_table(
            ["组", f"综合成本（{MAIN} 元档）", "报废金额", "缺货损失毛利", "外卖取消（A / B）", "菜品 WAPE", "原料 WAPE",
             "要货金额", "期末库存金额", "损失份数", "被动沽清次数", "沽清联动动作"], rows, num_cols=tuple(range(1, 12)))))
        names = {"forecast": "预测贡献：S0 相对「B1 + guard」", "guard": "沽清联动贡献：「B1 + guard」相对 B1",
                 "model": "模型贡献：S1 相对 S0"}
        crow = [[names[k], *(("未生成",) * len(TIERS) if v is None else [_fmt(v[p]) for p in TIERS])]
                for k, v in s["contributions"].items()]
        sections.append((f"种子 {seed}：贡献分解（节省的综合成本，正数为更好）",
                         C.html_table(["项", *[f"{p} 元档" for p in TIERS]], crow, num_cols=(1, 2, 3))))
        srow = [[g, *[_fmt(s["groups"][g]["composite_cost"][p]) for p in TIERS]] for g in sim.GROUPS if g in s["groups"]]
        srow.append(["S0 相对 B0 / B1", *[f"{CMP_TEXT[s['m3_check'][p]['s0_vs_b0']]} / "
                                          f"{CMP_TEXT[s['m3_check'][p]['s0_vs_b1']]}" for p in TIERS]])
        sections.append((f"种子 {seed}：惩罚单价敏感性（综合成本）",
                         C.html_table(["组", *[f"{p} 元档" for p in TIERS]], srow, num_cols=(1, 2, 3))))
    sections.append(l4_section(summary.get("l4")))
    sections.append(("简化假设", _ul(summary["assumptions"])))
    commit = summary.get("commit") or "未知"
    fz = summary.get("frozen")
    sub = (f"种子 {', '.join(map(str, summary['seeds']))}｜综合成本 = 报废金额 + 缺货损失毛利 + 外卖缺货取消单数 × 惩罚单价"
           f"（主档 {MAIN} 元）｜代码 {commit}{'（含未提交改动）' if summary.get('dirty_code') else ''}"
           + (f"｜冻结提交 {fz['commit']}" if fz else "") + f"｜生成于 {summary['generated_at']}")
    return C.render_html("备货专家评测报告", sub, sections)


# ---------- 入口 ----------

def parse_seeds(text: str) -> list[int]:
    try:
        seeds = [int(x) for x in text.split(",") if x.strip()]
    except ValueError:
        raise argparse.ArgumentTypeError(f"--seeds 应为逗号分隔的整数：{text!r}") from None
    if not seeds or len(set(seeds)) != len(seeds):
        raise argparse.ArgumentTypeError(f"--seeds 不能为空或重复：{text!r}")
    return seeds


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="evals/run.py", description="备货专家评测入口（默认：第一关、第三关）",
                                     allow_abbrev=False)
    parser.add_argument("--seeds", type=parse_seeds, default=[42], help="逗号分隔的种子，缺省 42")
    parser.add_argument("--notes", action="store_true",
                        help="先调用模型重新生成第二关存档（微基准 + 各种子评测期备注），逐条缓存、可续跑")
    parser.add_argument("--contracts", action="store_true", help="先跑第四关契约用例（单轮 claude -p），结果逐条保存")
    parser.add_argument("--cases", type=lambda t: [x for x in t.split(",") if x],
                        help="与 --contracts 合用：只跑这些用例，如 C3,C7")
    args = parser.parse_args(argv)
    if args.cases and not args.contracts:
        parser.error("--cases 须与 --contracts 合用")
    for s in args.seeds:  # 缺数据时自动生成：生成器同种子逐字节一致，不改变任何结果
        seed_dir = sim.SYNTHETIC / f"seed_{s}"
        if not (seed_dir / "events.csv").is_file():
            generate_seed(s, seed_dir)
            shown = seed_dir.relative_to(ROOT) if seed_dir.is_relative_to(ROOT) else seed_dir
            print(f"缺少种子 {s} 的合成数据，已生成到 {shown}/", file=sys.stderr)
    if args.notes:
        try:
            notes.generate(["bench", *(f"seed_{s}" for s in args.seeds)])
        except notes.NoteCallError as e:
            print(f"第二关存档未完成：{e}", file=sys.stderr)
            return 4
    if args.contracts:
        try:
            headless.run_contracts(args.cases)
        except (headless.ContractRunError, ValueError) as e:
            print(f"第四关未完成：{e}", file=sys.stderr)
            return 4
    l1 = run_l1()
    summary = build_summary(args.seeds, l1)
    REPORTS.mkdir(parents=True, exist_ok=True)
    C.write_json(REPORTS / "summary.json", summary)
    C.write_html(REPORTS / "report.html", render_report(summary))
    for line in conclusions(summary):
        print(line)
    print("报告：evals/reports/report.html；摘要：evals/reports/summary.json")
    return 0 if l1["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
