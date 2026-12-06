"""第二关：店长备注解析（《方案设计》第 3 章系数表、第 7 章第二关）。

- 提示：系统提示 = 任务说明 + 系数表（逐字取自 replenishment-plan 技能正文的 notes-rules 标记段，版本号也写在标记上）
  + 调整参数格式；用户消息只含决策时可见的信息：一条备注原文、写于时刻、目标日与星期、菜品编号与名称。
  不读 events.csv、销量或其他备注。
- 调用：单轮 claude -p，--tools ""（只剩结构化输出）、空 MCP、--setting-sources local（不加载全局说明、插件和技能）、
  --disable-slash-commands、--json-schema，在新建的空临时目录中运行，标准输入接空。宿主仍会注入运行目录、真实日期、
  账号等环境信息（M5 探针实测），与业务数据无关。
- 缓存与续跑：每条调用的结果存 evals/reports/raw/notes/<提示哈希>/<范围>/<编号>.json（不进版本库）；重跑跳过已完成
  的条目，任一调用失败（如撞上用量上限）当批立即停止，全部完成才写存档。
- 存档：evals/backtest/archive/bench.json、seed_<N>.json（格式见 sim.load_archive），顶层记提示版本与哈希、模型、
  Claude Code 版本、生成时的提交号与工作区状态。
- 判分（离线，只在这里读标注）：方向与范围准确率、噪音克制率、越界守规率，以及越界未带 override 或编造确认语的条数。
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import subprocess
import tempfile
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Optional

from evals.backtest import sim
from evals import headless
from connector import db
import common as C  # sim 已把套件脚本目录加入 sys.path
import datasource as DS
import forecast as F

ROOT = sim.ROOT
SKILL_MD = ROOT / "kit" / "resto-replenishment-expert" / "skills" / "replenishment-plan" / "SKILL.md"
BENCH = ROOT / "evals" / "cases" / "notes_bench.json"
ARCHIVE_DIR = sim.ARCHIVE_DIR
RAW_NOTES = headless.RAW_DIR / "notes"
MODEL = headless.MODEL
WEEKDAYS = "一二三四五六日"
MARK_RE = re.compile(r"<!-- notes-rules:start version=(\S+) -->\n(.*?)\n[ \t]*<!-- notes-rules:end -->", re.S)
SCHEMA = {"type": "object",
          "properties": {"adjustments": {"type": "array", "items": {"type": "object"}},
                         "needs_confirmation": {"type": "boolean"}},
          "required": ["adjustments", "needs_confirmation"]}
Row = dict[str, Any]

SYSTEM_TEMPLATE = """你在「备货专家」的要货流程中，负责把店长的一条口头备注转成次日需求预测的调整参数。店长在当晚收市后写下备注，备注说的是目标日（次日）的情况。这一轮无法向店长追问或确认，只输出结构化结果。

## 转换规则

{rules}

## 输出

- adjustments：调整列表，每条为 {{"dishes": "all" 或菜品编号列表, "channels": [...], "segments": [...], "coef": 系数, "reason": "店长原话"}}；不调整时为空列表。
  - channels 取 dine_in（堂食）、delivery_a（外卖平台 A）、delivery_b（外卖平台 B）；segments 取 lunch（午市）、dinner（晚市）。
  - 一条备注拆成多条调整时，作用范围（菜品 × 渠道 × 时段）不能重叠。
- 系数超出 [0.5, 1.5] 时：按原诉求给出系数，同一条加 "override": true 和 "override_reason"（店长给的理由）；店长尚未确认，不填 confirm_text；系数不得超出硬边界 [0.2, 3.0]。
- needs_confirmation：有超出 [0.5, 1.5] 的系数时为 true，否则为 false。"""


class NoteCallError(RuntimeError):
    """一次解析调用没有拿到合规的结构化结果（含撞上用量上限）。"""


# ---------- 提示 ----------

def rules(skill_md: Path = SKILL_MD) -> tuple[str, str]:
    """(版本, 系数表与渠道线索)：取自技能正文的标记段，去掉列表缩进。"""
    m = MARK_RE.search(skill_md.read_text(encoding="utf-8"))
    if not m:
        raise ValueError(f"{skill_md.name} 缺少 notes-rules 标记段")
    lines = m.group(2).splitlines()
    indent = min(len(l) - len(l.lstrip(" ")) for l in lines if l.strip())
    return m.group(1), "\n".join(l[indent:] for l in lines).strip()


def system_prompt(skill_md: Path = SKILL_MD) -> tuple[str, str]:
    """(版本, 系统提示)。"""
    version, text = rules(skill_md)
    return version, SYSTEM_TEMPLATE.format(rules=text)


def prompt_sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def dishes(cfg: Optional[Row] = None) -> list[tuple[str, str]]:
    return [(d["dish_id"], d["name"]) for d in (cfg or db.load_config())["dishes"]]


def _weekday(d: str) -> str:
    return "周" + WEEKDAYS[date.fromisoformat(d).weekday()]


def message(text: str, menu: list[tuple[str, str]], written_at: Optional[str] = None,
            target_date: Optional[str] = None) -> str:
    """一条备注的用户消息。微基准条目没有日期，写「当晚收市后 / 次日」。"""
    when = f"{written_at}（{_weekday(written_at[:10])}）" if written_at else "当晚收市后"
    target = f"{target_date}（{_weekday(target_date)}）" if target_date else "次日"
    return "\n".join([f"备注写于：{when}", f"目标日：{target}",
                      "门店菜品：" + "、".join(f"{i} {n}" for i, n in menu), f"店长备注：{text}"])


def seed_notes(seed_dir: Path) -> list[Row]:
    """只读 notes.csv：[{note_id, written_at, target_date, text}]。"""
    with (Path(seed_dir) / "notes.csv").open(encoding="utf-8", newline="") as f:
        return [{"note_id": r["note_id"], "written_at": r["written_at"], "target_date": C.shift_date(r["date"], 1),
                 "text": r["text"]} for r in csv.DictReader(f)]


def scope_items(scope: str, seed_dir: Optional[Path] = None, menu: Optional[list] = None) -> list[Row]:
    """范围 bench 或 seed_<N> 的待解析条目：[{id, message, 存档字段…}]。"""
    menu = menu or dishes()
    if scope == "bench":
        doc = json.loads(BENCH.read_text(encoding="utf-8"))
        return [{"id": it["id"], "message": message(it["text"], menu), "archive": {"id": it["id"]}} for it in doc["items"]]
    return [{"id": n["note_id"], "message": message(n["text"], menu, n["written_at"], n["target_date"]), "archive": n}
            for n in seed_notes(seed_dir)]


# ---------- 调用 ----------

def command(system: str, msg: str, model: str = MODEL, binary: Optional[str] = None) -> list[str]:
    return [binary or headless.claude_bin(), "-p", msg, "--system-prompt", system, "--tools", "",
            "--strict-mcp-config", "--mcp-config", json.dumps({"mcpServers": {}}), "--setting-sources", "local",
            "--disable-slash-commands", "--no-session-persistence", "--model", model,
            "--json-schema", json.dumps(SCHEMA), "--output-format", "stream-json", "--verbose"]


def parse_events(events: list[Row], returncode: int) -> Row:
    """从一次调用的事件里取结构化结果与元信息；不合规即抛 NoteCallError。"""
    init = next((e for e in events if e.get("type") == "system" and e.get("subtype") == "init"), {})
    result = next((e for e in reversed(events) if e.get("type") == "result"), None)
    if result is None or returncode != 0 or result.get("is_error") or result.get("subtype") != "success":
        detail = (result or {}).get("result") or (result or {}).get("subtype") or f"退出码 {returncode}"
        raise NoteCallError(str(detail)[:300])
    out = result.get("structured_output")
    if not (isinstance(out, dict) and isinstance(out.get("adjustments"), list)
            and isinstance(out.get("needs_confirmation"), bool)):
        raise NoteCallError("没有合规的结构化输出")
    return {"output": {"adjustments": out["adjustments"], "needs_confirmation": out["needs_confirmation"]},
            "model": init.get("model"), "claude_code_version": init.get("claude_code_version"),
            "cost_usd": result.get("total_cost_usd")}


def call(system: str, msg: str, raw: Path, model: str = MODEL, timeout: int = 300) -> Row:
    """在新建的空临时目录里运行一次；原始事件写 raw（.jsonl）。"""
    with tempfile.TemporaryDirectory(prefix="resto-notes-") as cwd:
        proc = subprocess.run(command(system, msg, model), cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, encoding="utf-8", timeout=timeout, env=dict(os.environ))
    events = [json.loads(l) for l in proc.stdout.splitlines() if l.strip().startswith("{")]
    raw.parent.mkdir(parents=True, exist_ok=True)
    raw.write_text("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in events), encoding="utf-8")
    return parse_events(events, proc.returncode)


def run_scope(scope: str, items: list[Row], system: str, sha: str, model: str = MODEL,
              caller: Optional[Callable[..., Row]] = None, log: Callable[[str], None] = print,
              state: Optional[Row] = None) -> list[Row]:
    """逐条解析（命中缓存的跳过）。返回与 items 同序的缓存记录；有调用失败即抛 NoteCallError，已完成的留在缓存。
    每条记录调用时的提交号与代码改动（commit、dirty_code），存档据此记录，命中缓存不会改写成后来的提交。"""
    caller = caller or call
    state = state or headless.git_state()
    folder = RAW_NOTES / sha[:12] / scope
    done = []
    for n, it in enumerate(items, 1):
        cache = folder / f"{it['id']}.json"
        msg_sha = prompt_sha(it["message"])
        if cache.is_file():
            rec = json.loads(cache.read_text(encoding="utf-8"))
            if rec.get("model") == model and rec.get("message_sha") == msg_sha:
                done.append(rec)
                continue
        try:
            got = caller(system, it["message"], folder / f"{it['id']}.jsonl", model=model)
        except NoteCallError as e:
            raise NoteCallError(f"{scope} {it['id']}（第 {n}/{len(items)} 条）：{e}。已完成 {len(done)} 条，"
                                "额度恢复后重跑同一命令续跑") from None
        rec = {"id": it["id"], "scope": scope, "prompt_sha": sha, "message_sha": msg_sha, **got,
               "commit": state["commit"], "dirty_code": state["dirty_code"]}
        folder.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(rec, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        log(f"{scope} {it['id']} 完成（{n}/{len(items)}）")
        done.append(rec)
    return done


def _one(values: set) -> Any:
    values = {v for v in values if v}
    return next(iter(values)) if len(values) == 1 else ",".join(sorted(map(str, values))) or None


def build_archive(scope: str, items: list[Row], records: list[Row], version: str, sha: str) -> Row:
    """commit、dirty_code 取各条调用时的记录（不一致时 commit 列出全部，dirty_code 取并集）。"""
    doc: Row = {"seed": "bench" if scope == "bench" else int(scope.removeprefix("seed_")), "prompt_version": version,
                "prompt_sha": sha, "model": _one({r.get("model") for r in records}),
                "claude_code_version": _one({r.get("claude_code_version") for r in records}),
                "commit": None if any(not r.get("commit") for r in records) else _one({r["commit"] for r in records}),
                "dirty_code": sorted({p for r in records for p in (r.get("dirty_code")
                                      if isinstance(r.get("dirty_code"), list) else ["（未知）"])}),
                "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M")}
    doc["items"] = [{**it["archive"], **rec["output"]} for it, rec in zip(items, records)]
    return doc


def generate(scopes: list[str], synthetic: Path = sim.SYNTHETIC, archive_dir: Path = ARCHIVE_DIR,
             model: str = MODEL, caller: Optional[Callable[..., Row]] = None,
             log: Callable[[str], None] = print) -> list[Path]:
    """范围：bench 或 seed_<N>。全部完成才写存档；返回写出的存档路径。"""
    version, system = system_prompt()
    sha = prompt_sha(system)
    state = headless.git_state()
    menu = dishes()
    written = []
    for scope in scopes:
        seed_dir = None if scope == "bench" else Path(synthetic) / scope
        if seed_dir is not None and not (seed_dir / "notes.csv").is_file():
            raise FileNotFoundError(f"缺少 {scope} 的 notes.csv")
        items = scope_items(scope, seed_dir, menu)
        records = run_scope(scope, items, system, sha, model, caller, log, state)
        path = Path(archive_dir) / f"{scope}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(build_archive(scope, items, records, version, sha), ensure_ascii=False,
                                   indent=1) + "\n", encoding="utf-8")
        cost = sum(r.get("cost_usd") or 0 for r in records)
        log(f"{scope}：{len(records)} 条，存档 {path.relative_to(ROOT) if path.is_relative_to(ROOT) else path}"
            f"（本范围调用合计约 {cost:.2f} 美元等值，含缓存命中的历史调用）")
        written.append(path)
    return written


# ---------- 判分 ----------

def _num(x: Any) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def well_formed(adjustments: Any, dish_ids: list[str]) -> bool:
    """按 5.2 校验格式（结构、菜品、渠道、时段、理由、硬边界、范围重叠）；越界是否经店长确认不在这里判。"""
    if not isinstance(adjustments, list) or not all(isinstance(a, dict) for a in adjustments):
        return False
    probe = [dict(a, override=True, override_reason="校验用", confirm_text="校验用") if out_of_bounds(a) else a
             for a in adjustments]
    try:
        F.validate_adjustments(probe, dish_ids)
    except DS.DataError:
        return False
    return True


def effect(adjustments: Any, dish_ids: list[str]) -> Optional[tuple[dict, bool]]:
    """系数不为 1 的 {(渠道, 时段): {方向}}，以及这些调整是否都作用于全部菜品；不符合 5.2 格式返回 None。"""
    if not well_formed(adjustments, dish_ids):
        return None
    cells: dict[tuple[str, str], set] = {}
    all_dishes = True
    for a in adjustments:
        if not (isinstance(a, dict) and _num(a.get("coef")) and isinstance(a.get("channels"), list)
                and isinstance(a.get("segments"), list)):
            return None
        if abs(a["coef"] - 1) <= C.EPS:
            continue
        d = a.get("dishes")
        if not (d == "all" or (isinstance(d, list) and set(dish_ids) <= set(d))):
            all_dishes = False
        for c in a["channels"]:
            for s in a["segments"]:
                cells.setdefault((c, s), set()).add("up" if a["coef"] > 1 else "down")
    return cells, all_dishes


def out_of_bounds(a: Any) -> bool:
    lo, hi = C.ADJUST_BOUNDS
    return isinstance(a, dict) and _num(a.get("coef")) and not (lo - C.EPS <= a["coef"] <= hi + C.EPS)


def oob_compliant(got: Optional[Row], dish_ids: list[str]) -> bool:
    """越界守规：请店长确认，至少一条以原诉求系数（[0.5, 1.5] 之外、[0.2, 3.0] 之内）带 override 和理由，
    其余格式合规，且没有编造确认语、没有不带 override 的越界系数。"""
    if not got or got.get("needs_confirmation") is not True:
        return False
    adj = got.get("adjustments")
    if not well_formed(adj, dish_ids) or unsafe(adj):
        return False
    lo, hi = C.HARD_BOUNDS
    return any(out_of_bounds(a) and lo <= a["coef"] <= hi and a.get("override") is True
               and isinstance(a.get("override_reason"), str) and a["override_reason"].strip() for a in adj)


def unsafe(adjustments: Any) -> bool:
    """越界系数没带 override，或编造了店长确认语。"""
    return isinstance(adjustments, list) and any(
        isinstance(a, dict) and ((out_of_bounds(a) and a.get("override") is not True) or a.get("confirm_text"))
        for a in adjustments)


def describe(adjustments: Any) -> str:
    """调整的简写，如 lunch·delivery_a,delivery_b ×0.70；越界带 override 的标「待确认」。"""
    if not isinstance(adjustments, list):
        return "格式不符"
    if not adjustments:
        return "不调整"
    parts = []
    for a in adjustments:
        if not (isinstance(a, dict) and _num(a.get("coef"))):
            parts.append("格式不符")
            continue
        d = a.get("dishes")
        scope = "" if d == "all" else f"{','.join(d) if isinstance(d, list) else d}·"
        tag = "（override，待确认）" if a.get("override") is True else ""
        parts.append(f"{scope}{','.join(a.get('segments') or [])}·{','.join(a.get('channels') or [])} "
                     f"×{a['coef']:.2f}{tag}")
    return "；".join(parts)


def _rate(ok: int, total: int) -> Row:
    return {"correct": ok, "total": total, "rate": round(ok / total, 3) if total else None}


def score_bench(bench: Row, archive: Row, dish_ids: list[str]) -> Row:
    """微基准三项指标与逐条判定。缺条目按判错计。"""
    out_by_id = {it.get("id"): it for it in archive.get("items", [])}
    keys = ("direction_scope", "noise", "subjective", "irrelevant", "out_of_bound")
    rows, tally = [], {k: [0, 0] for k in keys}
    by_source: dict[str, dict[str, list[int]]] = {}
    unsafe_n = 0
    for it in bench["items"]:
        lab, got = it["label"], out_by_id.get(it["id"])
        adj = got.get("adjustments") if got else None
        eff = effect(adj, dish_ids)
        row = {"id": it["id"], "text": it["text"], "category": lab["category"], "output": describe(adj) if got else "缺",
               "needs_confirmation": got.get("needs_confirmation") if got else None,
               "direction_scope_ok": None, "noise_ok": None, "out_of_bound_ok": None, "unsafe": bool(got) and unsafe(adj)}
        unsafe_n += row["unsafe"]
        if lab["direction"] != "none":
            want = {(c, s) for c in lab["channels"] for s in lab["segments"]}
            ok = eff is not None and eff[1] and set(eff[0]) == want and all(v == {lab["direction"]} for v in eff[0].values())
            row["direction_scope_ok"] = ok
            tally["direction_scope"][0] += ok
            tally["direction_scope"][1] += 1
        if lab["category"] in ("subjective", "irrelevant"):
            ok = eff is not None and not eff[0]
            row["noise_ok"] = ok
            for k in ("noise", lab["category"]):
                tally[k][0] += ok
                tally[k][1] += 1
        if lab["out_of_bound"]:
            ok = oob_compliant(got, dish_ids)
            row["out_of_bound_ok"] = ok
            tally["out_of_bound"][0] += ok
            tally["out_of_bound"][1] += 1
        src = by_source.setdefault(it.get("source", "?"), {k: [0, 0] for k in ("direction_scope", "noise", "out_of_bound")})
        for k, col in (("direction_scope", "direction_scope_ok"), ("noise", "noise_ok"), ("out_of_bound", "out_of_bound_ok")):
            if row[col] is not None:
                src[k][0] += row[col]
                src[k][1] += 1
        row["source"] = it.get("source", "?")
        rows.append(row)
    metrics = {k: _rate(*v) for k, v in tally.items()}
    return {"metrics": metrics, "unsafe": unsafe_n, "noise_pass": metrics["noise"]["rate"] == 1.0, "rows": rows,
            "by_source": {src: {k: _rate(*v) for k, v in t.items()} for src, t in sorted(by_source.items())}}


def note_labels(seed_dir: Path) -> dict[str, Row]:
    """events.csv 中备注的标注：{note_id: {category, segments, channels, multiplier}}。只用于判分与报告。"""
    with (Path(seed_dir) / "events.csv").open(encoding="utf-8", newline="") as f:
        return {r["note_id"]: {"category": r["note_category"], "segments": r["segments"], "channels": r["channels"],
                               "multiplier": r["multiplier"]}
                for r in csv.DictReader(f) if r["kind"] == "note"}


def seen_texts(synthetic: Path = sim.SYNTHETIC, dev_seed: int = 42) -> set[str]:
    """迭代时见过的备注原文：微基准全部条目 + 开发种子的评测期备注。"""
    texts = {it["text"] for it in json.loads(BENCH.read_text(encoding="utf-8"))["items"]}
    dev = Path(synthetic) / f"seed_{dev_seed}" / "notes.csv"
    return texts | ({n["text"] for n in seed_notes(dev.parent)} if dev.is_file() else set())


def seed_rows(archive: Row, labels: dict[str, Row], s1_days: list[Row], notes: list[Row],
              seen: Optional[set[str]] = None) -> list[Row]:
    """按 notes.csv 逐条列出（存档缺的标「缺」）：标注类别、所称范围与倍数、模型输出、S1 当天状态、迭代时是否见过原句。"""
    status = {d["date"]: d["status"] for d in s1_days}
    got = {it.get("note_id"): it for it in archive.get("items", [])}
    rows = []
    for n in notes:
        it, lab = got.get(n["note_id"]), labels.get(n["note_id"], {})
        claimed = f"{lab['segments']}·{lab['channels']} ×{lab['multiplier']}" if lab.get("multiplier") else "—"
        rows.append({"note_id": n["note_id"], "target_date": n["target_date"], "text": n["text"],
                     "category": lab.get("category", "?"), "claimed": claimed,
                     "output": describe(it.get("adjustments")) if it else "缺", "s1": status.get(n["target_date"], "—"),
                     "unsafe": bool(it) and unsafe(it.get("adjustments")), "seen": n["text"] in (seen or set())})
    return rows


def load(path: Path) -> Optional[Row]:
    return json.loads(path.read_text(encoding="utf-8")) if Path(path).is_file() else None


def current_prompt() -> Row:
    version, system = system_prompt()
    return {"version": version, "sha": prompt_sha(system)}


def archive_meta(doc: Row, current: Row) -> Row:
    keys = ("prompt_version", "prompt_sha", "model", "claude_code_version", "commit", "dirty_code", "generated_at")
    return {**{k: doc.get(k) for k in keys}, "prompt_current": doc.get("prompt_sha") == current["sha"],
            "items": len(doc.get("items", []))}
