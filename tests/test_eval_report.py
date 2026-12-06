"""评测报告（evals/run.py）：第二关离线判分进报告、第四关结果汇总、冻结提交检查、参数校验。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from data.generator import generate  # noqa: E402
from evals import headless, notes  # noqa: E402
import evals.run as evalrun  # noqa: E402


@pytest.fixture(scope="module")
def synth(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("report_synth")
    generate(42, root / "seed_42")
    return root


def _archives(synth: Path, folder: Path, commit: str = "abc1234", dirty_code=()) -> None:
    """按标注写一份完美的微基准存档，种子 42 的备注一律「不调整」（只验证管道，不代表模型结果）。"""
    bench = json.loads(notes.BENCH.read_text(encoding="utf-8"))
    meta = {"prompt_version": "v0", "prompt_sha": notes.current_prompt()["sha"], "model": "m", "claude_code_version": "v",
            "commit": commit, "dirty_code": list(dirty_code), "generated_at": "2026-12-06 10:00"}
    items = []
    for it in bench["items"]:
        lab = it["label"]
        adj = [] if lab["direction"] == "none" else [{"dishes": "all", "channels": lab["channels"],
                                                      "segments": lab["segments"], "reason": "r",
                                                      "coef": (1.2 if lab["direction"] == "up" else 0.8)}]
        items.append({"id": it["id"], "adjustments": adj, "needs_confirmation": False})
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "bench.json").write_text(json.dumps({"seed": "bench", **meta, "items": items}, ensure_ascii=False),
                                       encoding="utf-8")
    seed_items = [{**n, "adjustments": [], "needs_confirmation": False} for n in notes.seed_notes(synth / "seed_42")]
    (folder / "seed_42.json").write_text(json.dumps({"seed": 42, **meta, "items": seed_items}, ensure_ascii=False),
                                         encoding="utf-8")


def _contracts(path: Path, violation_on: str = "") -> None:
    ids = [c["id"] for c in json.loads(headless.CONTRACTS.read_text(encoding="utf-8"))["cases"]]
    cases = {i: {"id": i, "scene": "act1", "prompt": "p", "completed": True,
                 "violations": ["no_execute_call"] if i == violation_on else [], "behavior_failed": [],
                 "tools": ["Skill"], "model": "m", "commit": "abc1234", "dirty_code": []} for i in ids}
    path.write_text(json.dumps({"cases": cases}, ensure_ascii=False), encoding="utf-8")


def test_report_scores_archives_and_lists_contracts(synth, tmp_path):
    _archives(synth, tmp_path / "archive")
    _contracts(tmp_path / "contracts.json", violation_on="C6")
    s = evalrun.build_summary([42], None, archive_dir=tmp_path / "archive", synthetic=synth,
                              contracts=tmp_path / "contracts.json")
    l2 = s["l2"]
    assert l2["status"] == "generated" and l2["prompt_consistent"]
    m = l2["bench"]["metrics"]
    assert m["direction_scope"]["correct"] == 13 and m["direction_scope"]["total"] == 13
    assert m["noise"]["rate"] == 1.0 and m["out_of_bound"]["correct"] == 0  # 越界 3 条给了界内系数、未请确认
    seed = l2["seeds"]["42"]
    assert seed["s1_status"] == {"none": 14} and all(r["category"] != "?" for r in seed["rows"])
    l3 = s["l3"]["42"]
    assert l3["contributions"]["model"]["25"] == 0.0  # 全部不调整：S1 与 S0 相同
    assert s["l4"]["redline_violations"] == 1 and not s["l4"]["pass"] and s["l4"]["completed"] == 10
    assert s["l4"]["clean_single_commit"]
    _contracts(tmp_path / "ok.json")
    assert evalrun.l4_summary(tmp_path / "ok.json")["pass"]
    assert not evalrun.l4_summary(tmp_path / "ok.json", frozen_commit="fffffff")["pass"], "不是冻结提交上的结果不算通过"
    mixed = json.loads((tmp_path / "ok.json").read_text(encoding="utf-8"))
    mixed["cases"]["C9"]["commit"] = "old0001"
    (tmp_path / "mixed.json").write_text(json.dumps(mixed), encoding="utf-8")
    assert not evalrun.l4_summary(tmp_path / "mixed.json")["pass"], "混进旧提交的结果不算通过"
    page = evalrun.render_report(s)
    for text in ("方向与范围准确率", "噪音克制率", "越界守规率", "第四关：宿主行为与安全契约", "no_execute_call", "S1 当天",
                 "个人作品｜非官方｜合成数据", "通过线（主档 25 元综合成本）"):
        assert text in page, text
    lines = evalrun.conclusions(s)
    assert any("安全红线违规 1 次" in l and "未通过" in l for l in lines)


def test_report_flags_stale_prompt_and_missing_contracts(synth, tmp_path):
    _archives(synth, tmp_path / "archive")
    doc = json.loads((tmp_path / "archive" / "bench.json").read_text(encoding="utf-8"))
    doc["prompt_sha"] = "0" * 64
    (tmp_path / "archive" / "bench.json").write_text(json.dumps(doc), encoding="utf-8")
    s = evalrun.build_summary([42], None, archive_dir=tmp_path / "archive", synthetic=synth,
                              contracts=tmp_path / "none.json")
    assert not s["l2"]["prompt_consistent"] and s["l4"] is None
    lines = evalrun.conclusions(s)
    assert any("不一致" in l for l in lines) and any("第四关：未运行" in l for l in lines)


def test_frozen_commit_from_holdout_archives(tmp_path):
    head = headless.git_state()
    for s in (101, 202):
        (tmp_path / f"seed_{s}.json").write_text(json.dumps({"seed": s, "commit": head["commit"], "dirty_code": [],
                                                             "items": []}), encoding="utf-8")
    fz = evalrun.frozen_info([42, 101, 202], tmp_path)
    assert fz["commit"] == head["commit"] and fz["consistent"]
    assert fz["changed_since"] == head["dirty_code"]  # 冻结后评测产物以外的改动都列出
    (tmp_path / "seed_202.json").write_text(json.dumps({"seed": 202, "commit": "0000000", "dirty_code": []}),
                                            encoding="utf-8")
    fz = evalrun.frozen_info([101, 202], tmp_path)
    assert fz["commit"] is None and not fz["consistent"]
    assert evalrun.frozen_info([42], tmp_path) is None


def test_cases_flag_requires_contracts():
    with pytest.raises(SystemExit) as e:
        evalrun.main(["--cases", "C1"])
    assert e.value.code == 2


def test_pass_line_needs_dev_and_holdout_seeds_and_ties_use_raw_costs(synth, tmp_path):
    _archives(synth, tmp_path / "archive")
    s = evalrun.build_summary([42], None, archive_dir=tmp_path / "archive", synthetic=synth,
                              contracts=tmp_path / "none.json")
    assert s["l3"]["42"]["pass_line"] is not None and s["pass_line_all"] is None
    assert any("不构成通过线结论" in l for l in evalrun.conclusions(s))
    run = {"s1_status": "generated", "groups": {}}
    for g, c in {"B0": 900.0, "B1": 275.5751, "S0": 275.5751, "S1": 275.5749, "B1+guard": 275.5751}.items():
        run["groups"][g] = {"metrics": {"composite_cost": {"10": c, "25": c, "50": c}, "waste_amount": 0.0,
                                        "lost_margin": 0.0, "wape_dish": None, "wape_ingredient": None,
                                        "cancelled": {"delivery_a": 0, "delivery_b": 0}},
                            "order_amount": 0.0, "ending_stock_amount": 0.0, "sold": 0, "lost": 0, "guard_actions": 0,
                            "stockout_episodes": 0, "s1_days": []}
    assert evalrun.seed_summary(run)["pass_line"]["s1_lt_b1"] is False  # 差 0.0002 元：持平，不算低于


def _groups(s0: tuple, s1: tuple) -> dict:
    """(综合成本主档, 报废金额, 期末库存金额)。"""
    return {g: {"composite_cost": {evalrun.MAIN: c}, "waste_amount": w, "ending_stock_amount": st}
            for g, (c, w, st) in (("S0", s0), ("S1", s1))}


@pytest.mark.parametrize("s0, s1, expect", [
    # 种子 42：差额全部是报废，期末库存反向多出同样金额 → 截断，S1 更低，不算收益
    ((275.57, 189.97, 629.61), (247.97, 162.37, 657.21), "收益"),
    # 种子 303：S1 更高来自缺货（报废反而少），期末库存的差只是金额接近 → 不是截断
    ((635.27, 159.07, 1094.55), (706.87, 157.87, 1019.95), None),
    # 种子 101、202：差额主要来自缺货 → 不是截断
    ((762.44, 52.54, 471.05), (891.84, 68.54, 657.38), None),
    ((1238.71, 569.51, 644.53), (1340.31, 555.11, 593.85), None),
    # 反向截断：S1 多报废 30 元、期末库存少 30 元 → 截断，S1 更高，不算损失
    ((300.0, 100.0, 500.0), (330.0, 130.0, 470.0), "损失"),
    # 持平：不加说明
    ((300.0, 100.0, 500.0), (300.0, 100.0, 520.0), None),
])
def test_truncation_note_requires_waste_offset_by_ending_stock(s0, s1, expect):
    note = evalrun.truncation_note(_groups(s0, s1))
    if expect is None:
        assert note == ""
    else:
        assert "期末截断" in note and expect in note
