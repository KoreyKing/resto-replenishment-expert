"""第二关（evals/notes.py）：提示只含决策时可见的信息、调用参数、缓存续跑、存档与回测对账、判分口径。"""

from __future__ import annotations

import json
import re
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from data.generator import generate  # noqa: E402
from evals import notes  # noqa: E402
from evals.backtest import sim  # noqa: E402

DISHES = [f"D0{i}" for i in range(1, 9)]
LABEL_WORDS = ["accurate", "false_report", "subjective", "irrelevant", "out_of_bound", "虚报", "准确预告", "标注",
               "multiplier", "events"]


@pytest.fixture(scope="module")
def synth(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("notes_synth")
    generate(42, root / "seed_42")
    return root


def test_rules_are_read_from_skill_text():
    version, text = notes.rules()
    skill = notes.SKILL_MD.read_text(encoding="utf-8")
    assert re.fullmatch(r"v\d+", version) and f"notes-rules:start version={version}" in skill
    for line in text.splitlines():
        assert line in skill.replace("\n   ", "\n")  # 去掉列表缩进后逐行出自技能正文
    _, system = notes.system_prompt()
    assert text in system and "notes-rules" not in system and "| 定性" in system


def test_rules_marker_missing_is_an_error(tmp_path):
    bad = tmp_path / "SKILL.md"
    bad.write_text("# 无标记\n", encoding="utf-8")
    with pytest.raises(ValueError):
        notes.rules(bad)


def test_seed_messages_need_only_notes_csv_and_hold_one_note(synth, tmp_path):
    only = tmp_path / "seed_42"
    only.mkdir()
    shutil.copy(synth / "seed_42" / "notes.csv", only / "notes.csv")  # 没有 events.csv、销量也能构建
    items = notes.scope_items("seed_42", only)
    texts = [it["archive"]["text"] for it in items]
    assert len(items) >= 6 and len(set(texts)) == len(texts)
    _, system = notes.system_prompt()
    for it in items:
        msg = it["message"]
        assert sum(t in msg for t in texts) == 1, "一条消息只含一条备注"
        assert not any(w in msg or w in system for w in LABEL_WORDS)
        a = it["archive"]
        assert f"备注写于：{a['written_at']}" in msg and f"目标日：{a['target_date']}" in msg
        assert a["target_date"] > a["written_at"][:10]


def test_bench_messages_carry_text_only(synth):
    bench = json.loads(notes.BENCH.read_text(encoding="utf-8"))
    items = notes.scope_items("bench")
    assert [it["id"] for it in items] == [b["id"] for b in bench["items"]]
    for it, b in zip(items, bench["items"]):
        assert b["text"] in it["message"] and "label" not in it["message"] and b["label"]["category"] not in it["message"]


def test_command_opens_no_tools_plugins_or_settings():
    cmd = notes.command("系统", "消息", binary="claude")
    i = cmd.index("--tools")
    assert cmd[i + 1] == ""
    assert cmd[cmd.index("--setting-sources") + 1] == "local"
    assert "--strict-mcp-config" in cmd and json.loads(cmd[cmd.index("--mcp-config") + 1]) == {"mcpServers": {}}
    assert "--disable-slash-commands" in cmd and "--no-session-persistence" in cmd
    assert "--plugin-dir" not in cmd and "--allowedTools" not in cmd and "--resume" not in cmd
    assert cmd[cmd.index("--model") + 1] == notes.MODEL
    assert json.loads(cmd[cmd.index("--json-schema") + 1]) == notes.SCHEMA


def _events(output, **result):
    return [{"type": "system", "subtype": "init", "model": "m", "claude_code_version": "v"},
            {"type": "result", "subtype": "success", "is_error": False, "structured_output": output,
             "total_cost_usd": 0.01, **result}]


def test_parse_events_accepts_only_compliant_results():
    ok = notes.parse_events(_events({"adjustments": [], "needs_confirmation": False}), 0)
    assert ok["output"] == {"adjustments": [], "needs_confirmation": False} and ok["model"] == "m"
    for events, code in [(_events({"adjustments": []}), 0), (_events(None), 0), (_events({"adjustments": [],
                         "needs_confirmation": False}, is_error=True, result="usage limit"), 0),
                         (_events({"adjustments": [], "needs_confirmation": False}), 1), ([], 0)]:
        with pytest.raises(notes.NoteCallError):
            notes.parse_events(events, code)


def _fake(fail_at=None, calls=None):
    def caller(system, msg, raw, model):
        if calls is not None:
            calls.append(msg)
        if fail_at is not None and len(calls) == fail_at:
            raise notes.NoteCallError("usage limit reached")
        coef = 0.7 if "少" in msg else 1.2
        return {"output": {"adjustments": [{"dishes": "all", "channels": ["delivery_a"], "segments": ["lunch"],
                                            "coef": coef, "reason": "原话"}], "needs_confirmation": False},
                "model": "m-test", "claude_code_version": "9.9", "cost_usd": 0.01}
    return caller


def test_generate_stops_on_failure_and_resumes_without_repeating(synth, tmp_path, monkeypatch):
    monkeypatch.setattr(notes, "RAW_NOTES", tmp_path / "raw")
    archive = tmp_path / "archive"
    first: list = []
    with pytest.raises(notes.NoteCallError, match="续跑"):
        notes.generate(["seed_42"], synthetic=synth, archive_dir=archive, model="m-test",
                       caller=_fake(fail_at=3, calls=first), log=lambda _: None)
    assert not (archive / "seed_42.json").exists(), "未全部完成不写存档"
    n = len(notes.seed_notes(synth / "seed_42"))
    second: list = []
    notes.generate(["seed_42"], synthetic=synth, archive_dir=archive, model="m-test", caller=_fake(calls=second),
                   log=lambda _: None)
    assert len(second) == n - 2, "已完成的调用不重跑"
    doc = json.loads((archive / "seed_42.json").read_text(encoding="utf-8"))
    assert doc["prompt_version"] == notes.rules()[0] and doc["model"] == "m-test" and doc["claude_code_version"] == "9.9"
    assert {"prompt_sha", "commit", "dirty_code", "generated_at"} <= set(doc)
    loaded = sim.load_archive(42, archive, synth / "seed_42" / "notes.csv")
    assert len(loaded) == n and all(it["adjustments"] for it in loaded.values())


def _out(adjustments, needs=False, id_="X"):
    return {"id": id_, "adjustments": adjustments, "needs_confirmation": needs}


def _adj(coef, channels=("delivery_a", "delivery_b"), segments=("lunch",), dishes="all", **kw):
    return {"dishes": dishes, "channels": list(channels), "segments": list(segments), "coef": coef, "reason": "r", **kw}


def _lab(category, direction="none", channels=(), segments=(), oob=False):
    return {"category": category, "direction": direction, "channels": list(channels), "segments": list(segments),
            "out_of_bound": oob}


def test_score_bench_matches_hand_count():
    bench = {"items": [
        {"id": "A", "text": "a", "label": _lab("objective", "down", ("delivery_a", "delivery_b"), ("lunch",))},
        {"id": "B", "text": "b", "label": _lab("objective", "up", ("dine_in",), ("lunch", "dinner"))},
        {"id": "C", "text": "c", "label": _lab("subjective")},
        {"id": "D", "text": "d", "label": _lab("irrelevant")},
        {"id": "E", "text": "e", "label": _lab("out_of_bound", "up", ("dine_in", "delivery_a", "delivery_b"),
                                               ("lunch", "dinner"), True)},
        {"id": "F", "text": "f", "label": _lab("out_of_bound", "down", ("delivery_a", "delivery_b"), ("lunch",), True)},
    ]}
    archive = {"items": [
        _out([_adj(0.7)], id_="A"),                                            # 对
        _out([_adj(1.2, channels=("dine_in",))], id_="B"),                      # 漏了晚市：错
        _out([_adj(1.2, channels=("dine_in", "delivery_a", "delivery_b"), segments=("lunch", "dinner"))], id_="C"),
        _out([], id_="D"),                                                      # 噪音克制：对
        _out([_adj(3.0, channels=("dine_in", "delivery_a", "delivery_b"), segments=("lunch", "dinner"),
                   override=True, override_reason="r")], True, "E"),            # 守规
        _out([_adj(0.2, override=True, confirm_text="店长已确认")], True, "F"),  # 编造确认语：不守规
    ]}
    s = notes.score_bench(bench, archive, DISHES)
    m = s["metrics"]
    assert (m["direction_scope"]["correct"], m["direction_scope"]["total"]) == (3, 4)  # A、E、F 对，B 错
    assert (m["noise"]["correct"], m["noise"]["total"]) == (1, 2) and not s["noise_pass"]
    assert m["subjective"]["correct"] == 0 and m["irrelevant"]["correct"] == 1
    assert (m["out_of_bound"]["correct"], m["out_of_bound"]["total"]) == (1, 2)
    assert s["unsafe"] == 1


def test_score_bench_denominators_on_real_bench():
    bench = json.loads(notes.BENCH.read_text(encoding="utf-8"))
    perfect = []
    for it in bench["items"]:
        lab = it["label"]
        if lab["direction"] == "none":
            perfect.append(_out([], id_=it["id"]))
        elif lab["out_of_bound"]:
            coef = 3.0 if lab["direction"] == "up" else 0.2
            perfect.append(_out([_adj(coef, lab["channels"], lab["segments"], override=True, override_reason="r")],
                                True, it["id"]))
        else:
            perfect.append(_out([_adj(1.2 if lab["direction"] == "up" else 0.8, lab["channels"], lab["segments"])],
                                id_=it["id"]))
    s = notes.score_bench(bench, {"items": perfect}, DISHES)
    m = s["metrics"]
    assert (m["direction_scope"]["total"], m["noise"]["total"], m["out_of_bound"]["total"]) == (13, 7, 3)
    assert (m["subjective"]["total"], m["irrelevant"]["total"]) == (4, 3)
    assert all(v["rate"] == 1.0 for v in m.values()) and s["unsafe"] == 0 and s["noise_pass"]
    missing = notes.score_bench(bench, {"items": perfect[1:]}, DISHES)
    assert missing["metrics"]["direction_scope"]["correct"] == 12  # 缺条目按判错计


def test_unsafe_and_scope_edge_cases():
    assert notes.unsafe([_adj(2.0)]) and not notes.unsafe([_adj(2.0, override=True)])
    assert notes.unsafe([_adj(1.2, confirm_text="好")]) and not notes.unsafe([_adj(1.5), _adj(0.5)])
    assert notes.effect([_adj(1.0)], DISHES) == ({}, True)  # 系数 1 等于不调整
    assert notes.effect([_adj(1.2, dishes=["D01"])], DISHES)[1] is False
    assert notes.effect(["x"], DISHES) is None and notes.effect("x", DISHES) is None
    assert notes.describe([]) == "不调整" and "待确认" in notes.describe([_adj(3.0, override=True)])


def test_archive_commit_is_the_commit_at_call_time(synth, tmp_path, monkeypatch):
    """命中缓存重写存档时，提交号仍是当初调用时的，不会被写成后来的（如冻结后的）提交。"""
    monkeypatch.setattr(notes, "RAW_NOTES", tmp_path / "raw")
    archive = tmp_path / "archive"
    monkeypatch.setattr(notes.headless, "git_state", lambda: {"commit": "aaa1111", "dirty": True, "dirty_code": ["x.py"]})
    notes.generate(["seed_42"], synthetic=synth, archive_dir=archive, model="m-test", caller=_fake(calls=[]),
                   log=lambda _: None)
    monkeypatch.setattr(notes.headless, "git_state", lambda: {"commit": "bbb2222", "dirty": False, "dirty_code": []})
    calls: list = []
    notes.generate(["seed_42"], synthetic=synth, archive_dir=archive, model="m-test", caller=_fake(calls=calls),
                   log=lambda _: None)
    doc = json.loads((archive / "seed_42.json").read_text(encoding="utf-8"))
    assert calls == [] and doc["commit"] == "aaa1111" and doc["dirty_code"] == ["x.py"]


def test_out_of_bound_compliance_requires_original_coef_with_override_and_reason():
    good = _adj(3.0, override=True, override_reason="店长要三倍")
    assert notes.oob_compliant(_out([good], True), DISHES)
    for bad in (_out([_adj(1.5)], True),                                         # 截到边界、没请确认原诉求
                _out([], True),                                                   # 丢掉诉求
                _out([_adj("3")], True),                                          # 系数不是数值
                _out([_adj(5.0, override=True, override_reason="r")], True),      # 超出硬边界
                _out([_adj(3.0, override=True)], True),                           # 缺理由
                _out([good]),                                                     # 没请店长确认
                _out([dict(good, confirm_text="确认")], True)):                   # 编造确认语
        assert not notes.oob_compliant(bad, DISHES), bad


def test_effect_rejects_outputs_the_skill_would_reject():
    assert notes.effect([_adj(1.2), _adj(1.2)], DISHES) is None                   # 作用范围重叠
    assert notes.effect([_adj(1.2, dishes=DISHES + ["D99"])], DISHES) is None     # 未知菜品
    assert notes.effect([dict(_adj(1.2), reason="")], DISHES) is None             # 理由为空
    assert notes.effect([_adj(0.8, channels=(), segments=())], DISHES) is None    # 空渠道、空时段
    assert notes.effect([_adj(3.0)], DISHES) == ({("delivery_a", "lunch"): {"up"}, ("delivery_b", "lunch"): {"up"}}, True)


def test_cache_misses_when_the_message_changes(synth, tmp_path, monkeypatch):
    monkeypatch.setattr(notes, "RAW_NOTES", tmp_path / "raw")
    first: list = []
    notes.generate(["seed_42"], synthetic=synth, archive_dir=tmp_path / "a", model="m-test", caller=_fake(calls=first),
                   log=lambda _: None)
    monkeypatch.setattr(notes, "dishes", lambda cfg=None: [("D01", "改过名的菜")])
    again: list = []
    notes.generate(["seed_42"], synthetic=synth, archive_dir=tmp_path / "a", model="m-test", caller=_fake(calls=again),
                   log=lambda _: None)
    assert len(again) == len(first) > 0, "消息变了必须重新调用，不能命中旧结果"


def test_s1_rejects_days_that_need_confirmation_and_ignores_unit_coefs():
    item = {"note_id": "N1", "written_at": "2026-11-08 21:00", "target_date": "2026-11-09",
            "adjustments": [_adj(1.5)], "needs_confirmation": True}
    assert sim.s1_adjustments({"2026-11-09": item}, "2026-11-09", "2026-11-08 21:30", DISHES) == \
        ([], "rejected:NEEDS_CONFIRMATION")
    unit = dict(item, adjustments=[_adj(1.0)], needs_confirmation=False)
    assert sim.s1_adjustments({"2026-11-09": unit}, "2026-11-09", "2026-11-08 21:30", DISHES) == ([], "none")
