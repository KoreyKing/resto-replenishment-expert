"""评测入口（《方案设计》第 7 章）：默认跑第一关（pytest）和第三关（14 天回测），并报告第二关存档状态。

用法：uv run python evals/run.py [--seeds 42[,101,...]]

- 输出 evals/reports/report.html（页脚印「个人作品｜非官方｜合成数据」）和 evals/reports/summary.json。
- 种子数据须先由生成器生成（uv run python -m data.generator --seed N）；本入口不自动生成，避免在冻结前误生成留出种子。
- 重新生成第二关存档（--notes）与第四关（--contracts）尚未接入。
退出码：0 报告已生成且第一关通过；1 第一关有失败；2 参数无效；3 缺种子数据。
"""

from __future__ import annotations

import argparse
import html
import json
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from evals.backtest import sim  # noqa: E402  （sim 负责把套件脚本目录加入 sys.path）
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
    cost = {g: v["composite_cost"] for g, v in groups.items()}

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
    def git(*args: str) -> str:
        r = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True)
        return r.stdout.strip() if r.returncode == 0 else ""
    return {"commit": git("rev-parse", "--short", "HEAD") or None, "dirty": bool(git("status", "--porcelain"))}


def build_summary(seeds: list[int], l1: Optional[Row], archive_dir: Path = sim.ARCHIVE_DIR,
                  synthetic: Path = sim.SYNTHETIC) -> Row:
    l3 = {str(s): seed_summary(sim.run_seed(s, synthetic / f"seed_{s}", archive_dir=archive_dir)) for s in seeds}
    l2_ready = all(v["s1"] == "generated" for v in l3.values())
    return {"generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"), **git_info(), "seeds": seeds,
            "penalties": [int(p) for p in TIERS], "main_penalty": int(MAIN),
            "l1": l1, "l2": {"status": "generated" if l2_ready else "not_generated"},
            "l3": l3, "assumptions": ASSUMPTIONS}


# ---------- 报告 ----------

CMP_TEXT = {"lower": "更低", "tie": "持平", "higher": "更高"}


def _yes(b: Optional[bool]) -> str:
    return "—" if b is None else ("是" if b else "否")


def _fmt(x: Optional[float], nd: int = 2) -> str:
    return "—" if x is None else f"{x:.{nd}f}"


def _ul(items: list[str]) -> str:
    return "<ul>" + "".join(f"<li>{html.escape(i)}</li>" for i in items) + "</ul>"


def conclusions(summary: Row) -> list[str]:
    out = []
    l1 = summary["l1"]
    if l1 is not None:
        out.append(f"第一关：{l1['passed']} 项通过，{l1['failed'] + l1['error']} 项失败。")
    out.append("第二关：店长备注解析存档未生成，S1 与模型贡献暂缺。" if summary["l2"]["status"] != "generated"
               else "第二关：存档已生成。")
    for seed, s in summary["l3"].items():
        g = s["groups"]
        c = {k: v["composite_cost"][MAIN] for k, v in g.items()}
        chk = s["m3_check"][MAIN]
        out.append(f"第三关 种子 {seed}（主档 {MAIN} 元）：S0 综合成本 {c['S0']:.2f} 元，B0 {c['B0']:.2f} 元，"
                   f"B1 {c['B1']:.2f} 元；S0 相对 B0 {CMP_TEXT[chk['s0_vs_b0']]}，相对 B1 {CMP_TEXT[chk['s0_vs_b1']]}"
                   f"（差 {c['S0'] - c['B1']:+.2f} 元）；S0 外卖取消单数不高于 B1：{_yes(s['s0_cancel_le_b1'])}。")
        pl = s["pass_line"]
        out.append(f"种子 {seed} 通过线（S1 低于 B0 和 B1，且外卖取消单数不高于 B1）："
                   + ("待 S1（第二关存档未生成）" if pl is None else
                      ("通过" if all(pl.values()) else "未通过")
                      + f"（低于 B0：{_yes(pl['s1_lt_b0'])}，低于 B1：{_yes(pl['s1_lt_b1'])}，"
                        f"取消单数不高于 B1：{_yes(pl['s1_cancel_le_b1'])}）"))
    return out


def render_report(summary: Row) -> str:
    sections = [("结论", _ul(conclusions(summary)))]
    l1 = summary["l1"]
    sections.append(("第一关：单元测试", "<p>未运行</p>" if l1 is None else C.html_table(
        ["通过", "失败", "错误", "跳过"], [[l1["passed"], l1["failed"], l1["error"], l1["skipped"]]], num_cols=(0, 1, 2, 3))))
    sections.append(("第二关：店长备注解析", "<p>" + html.escape(
        "存档未生成：模型解析评测期店长备注的存档尚未生成，第二关不判分，第三关不跑 S1。"
        if summary["l2"]["status"] != "generated" else "存档已生成。") + "</p>"))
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
    sections.append(("简化假设", _ul(summary["assumptions"])))
    commit = summary.get("commit") or "未知"
    sub = (f"种子 {', '.join(map(str, summary['seeds']))}｜综合成本 = 报废金额 + 缺货损失毛利 + 外卖缺货取消单数 × 惩罚单价"
           f"（主档 {MAIN} 元）｜代码 {commit}{'（含未提交改动）' if summary.get('dirty') else ''}｜生成于 {summary['generated_at']}")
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
    args = parser.parse_args(argv)
    missing = [s for s in args.seeds if not (sim.SYNTHETIC / f"seed_{s}" / "events.csv").is_file()]
    if missing:
        cmds = "；".join(f"uv run python -m data.generator --seed {s}" for s in missing)
        print(f"缺少种子数据：{missing}。先运行 {cmds}（留出种子 101、202、303 须在 F2 冻结并提交后才生成，"
              "见《开发计划》第 3 节）", file=sys.stderr)
        return 3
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
