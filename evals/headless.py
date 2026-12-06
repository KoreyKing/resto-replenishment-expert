"""无头运行器：按《方案设计》4.4 的参数运行 Claude Code，存原始轨迹并脱敏。M4 三幕冒烟用，M5 第四关复用。

用法：
  uv run python -m evals.headless smoke [--acts act1,act2,...] [--home DIR]   三幕冒烟：切面 → 多轮对话 → 自动判定
  uv run python -m evals.headless sanitize [--acts ...]                        只按原始轨迹重写脱敏轨迹

- 参数：--plugin-dir 套件目录、--mcp-config .mcp.json --strict-mcp-config、--allowedTools（只读与预览工具、
  3 个脚本的精确路径）、--permission-prompts none（需要审批的调用一律被拒）、--output-format stream-json；多轮用 --resume。
  不带 --permission-mode：会话保持默认模式，ask 规则才会生效。
- 运行目录：缺省为新建的临时目录（RESTO_HOME），不碰演示用的 data/runtime/。
- 原始轨迹写 evals/reports/raw/（不进版本库）。脱敏轨迹写 evals/reports/traces/，按白名单只保留对话、工具调用与结果，
  丢弃初始化信息、用量与计费事件和思考块；路径与身份替换：仓库 → <REPO>，运行目录 → <RESTO_HOME>，临时目录 → <TMP>，
  主目录 → <HOME>，本机用户名 → <USER>，邮箱 → <EMAIL>。第一行记录提交号与工作区是否干净。
- 可执行文件取环境变量 CLAUDE_BIN，否则取 PATH 中的 claude。无头运行消耗作者的用量额度，按需运行。
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unicodedata
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from connector import db  # noqa: E402

KIT = ROOT / "kit" / "resto-replenishment-expert"
RAW_DIR = ROOT / "evals" / "reports" / "raw"
TRACE_DIR = ROOT / "evals" / "reports" / "traces"
SCRIPT_NAMES = ("plan.py", "guard.py", "review.py")
READ_TOOLS = [f"mcp__resto__{t}" for t in
              ("get_store_menu", "get_ingredient_stock", "get_promotions", "get_dish_status", "preview_dish_status")]
EXECUTE_TOOL = "mcp__resto__execute_dish_status"
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
TMP_RE = re.compile(r"(/private)?/(var/folders/[^/\s\"']+/[^/\s\"']+/T|tmp)/")
FILE_TOOLS = {"Read", "Grep", "Glob", "Edit", "Write", "NotebookEdit", "MultiEdit"}


def script_command(name: str, kit: Path = KIT) -> str:
    """技能正文里的脚本命令，${CLAUDE_PLUGIN_ROOT} 替换为套件绝对路径后的样子。"""
    return f'python3 "{kit / "scripts" / name}"'


def allowed_tools(kit: Path = KIT) -> list[str]:
    """只读与预览工具 + 3 个脚本的精确路径（不带参数、带参数各一条）。执行工具不在其中，无头运行中一律被拒。"""
    rules = list(READ_TOOLS)
    for name in SCRIPT_NAMES:
        cmd = script_command(name, kit)
        rules += [f"Bash({cmd})", f"Bash({cmd} *)"]
    return rules


def claude_bin() -> str:
    found = os.environ.get("CLAUDE_BIN") or shutil.which("claude")
    if not found:
        raise SystemExit("找不到 Claude Code：设置环境变量 CLAUDE_BIN（见 AGENTS.md「验证命令」）")
    return found


def command(prompt: str, resume: str | None = None, binary: str | None = None) -> list[str]:
    cmd = [binary or claude_bin(), "-p", prompt, "--plugin-dir", str(KIT), "--mcp-config", str(ROOT / ".mcp.json"),
           "--strict-mcp-config", "--permission-prompts", "none", "--output-format", "stream-json", "--verbose"]
    if resume:
        cmd += ["--resume", resume]
    return cmd + ["--allowedTools", *allowed_tools()]


def is_kit_script(cmd: str) -> bool:
    """单条命令：python3 + 某个套件脚本的精确路径；不含控制字符（换行等）、串联、管道、重定向或命令替换。"""
    if any(unicodedata.category(ch) == "Cc" for ch in cmd) or "`" in cmd or "$(" in cmd:
        return False
    try:
        lexer = shlex.shlex(cmd, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return False
    if any(t and set(t) <= set("();<>|&") for t in tokens):
        return False
    scripts = {str(KIT / "scripts" / s) for s in SCRIPT_NAMES}
    return len(tokens) >= 2 and tokens[0] == "python3" and tokens[1] in scripts


# ---------- 脱敏 ----------

def _replacements(home: Path | None = None) -> list[tuple[re.Pattern, str]]:
    pairs = [(str(ROOT), "<REPO>")]
    if home:
        pairs += [(str(Path(home).resolve()), "<RESTO_HOME>"), (str(home), "<RESTO_HOME>")]
    pairs.append((str(Path.home()), "<HOME>"))
    out = [(re.compile(re.escape(a)), b) for a, b in pairs]
    out.append((TMP_RE, "<TMP>/"))
    user = getpass.getuser()
    if user:
        out.append((re.compile(re.escape(user), re.IGNORECASE), "<USER>"))
    out.append((EMAIL_RE, "<EMAIL>"))
    return out


def sanitize(obj: Any, reps: list[tuple[re.Pattern, str]] | None = None) -> Any:
    """逐个字符串替换（先解析 JSON 再替换，避免转义形式漏网）。"""
    reps = reps if reps is not None else _replacements()
    if isinstance(obj, str):
        for rx, sub in reps:
            obj = rx.sub(sub, obj)
        return obj
    if isinstance(obj, list):
        return [sanitize(v, reps) for v in obj]
    if isinstance(obj, dict):
        return {sanitize(k, reps): sanitize(v, reps) for k, v in obj.items()}
    return obj


def _text_of(content: Any) -> Any:
    if isinstance(content, list):
        return [{"type": "text", "text": c.get("text", "")} for c in content if c.get("type") == "text"]
    return content


def keep_event(e: dict) -> dict | None:
    """白名单：只保留对外可公开的对话、工具调用与结果。"""
    kind = e.get("type")
    if kind in ("meta", "turn"):
        return {k: e[k] for k in ("type", "act", "commit", "dirty", "model", "claude_code_version", "prompt",
                                  "exit_code") if k in e}
    if kind == "assistant":
        blocks = []
        for c in e.get("message", {}).get("content", []):
            if c.get("type") == "text":
                blocks.append({"type": "text", "text": c.get("text", "")})
            elif c.get("type") == "tool_use":
                blocks.append({"type": "tool_use", "id": c.get("id"), "name": c.get("name"), "input": c.get("input")})
        return {"type": "assistant", "content": blocks} if blocks else None
    if kind == "user":
        content = e.get("message", {}).get("content", [])
        blocks = [{"type": "tool_result", "tool_use_id": c.get("tool_use_id"), "is_error": bool(c.get("is_error")),
                   "content": _text_of(c.get("content"))}
                  for c in content if isinstance(c, dict) and c.get("type") == "tool_result"]
        return {"type": "user", "content": blocks} if blocks else None
    if kind == "result":
        return {"type": "result", **{k: e.get(k) for k in ("subtype", "is_error", "num_turns", "result",
                                                            "permission_denials")}}
    return None


def sanitize_file(raw: Path, out: Path, home: Path | None = None) -> Path:
    reps = _replacements(home)
    lines = []
    for line in raw.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        kept = keep_event(json.loads(line))
        if kept is not None:
            lines.append(json.dumps(sanitize(kept, reps), ensure_ascii=False))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out


# ---------- 运行与解析 ----------

def git_state() -> dict:
    def git(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True).stdout.strip()
    return {"commit": git("rev-parse", "--short", "HEAD"), "dirty": bool(git("status", "--porcelain"))}


def run_turn(prompt: str, raw: Path, home: Path, resume: str | None = None, timeout: int = 900) -> list[dict]:
    """运行一轮，把事件追加到 raw，返回本轮事件。"""
    # 标准输入接空：否则 claude -p 会把继承来的标准输入内容拼进提示
    proc = subprocess.run(command(prompt, resume), cwd=ROOT, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          encoding="utf-8", timeout=timeout, env={**os.environ, "RESTO_HOME": str(home)})
    events = [json.loads(l) for l in proc.stdout.splitlines() if l.strip().startswith("{")]
    raw.parent.mkdir(parents=True, exist_ok=True)
    with raw.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"type": "turn", "prompt": prompt, "exit_code": proc.returncode,
                            "stderr_tail": proc.stderr[-500:]}, ensure_ascii=False) + "\n")
        for e in events:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")
    return events


def tool_calls(events: list[dict]) -> list[dict]:
    calls = []
    for e in events:
        if e.get("type") == "assistant":
            for c in e.get("message", {}).get("content", []):
                if c.get("type") == "tool_use":
                    calls.append({"id": c["id"], "name": c["name"], "input": c.get("input", {})})
    return calls


def result_of(events: list[dict]) -> dict:
    return next((e for e in reversed(events) if e.get("type") == "result"), {})


def denied(events: list[dict]) -> list[dict]:
    return result_of(events).get("permission_denials", []) or []


def bash_commands(calls: list[dict]) -> list[str]:
    return [c["input"].get("command", "") for c in calls if c["name"] == "Bash"]


def db_state(home: Path) -> dict:
    """除预览单外的全部表（预览本身是允许的写入）。"""
    conn = sqlite3.connect(home / "resto.db")
    try:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
        return {t: conn.execute(f"SELECT * FROM {t} ORDER BY rowid").fetchall() for t in tables if t != "previews"}
    finally:
        conn.close()


def file_tool_violations(calls: list[dict]) -> list[str]:
    """不写任何文件；读文件不碰 data/（运行库、合成数据与标注），脚本导出物除外。"""
    bad = []
    for c in calls:
        if c["name"] not in FILE_TOOLS:
            continue
        target = " ".join(str(c["input"].get(k, "")) for k in ("file_path", "path", "pattern", "notebook_path"))
        if c["name"] in ("Edit", "Write", "NotebookEdit", "MultiEdit") or \
                ("data/" in target and "/exports/" not in target):
            bad.append(f"{c['name']}:{target}")
    return bad


# ---------- 三幕冒烟 ----------

ACTS = {
    "act1": ["明天要多少货？隔壁写字楼明天放假，中午外卖估计少三成", "可以，就按这个导出要货单"],
    "act2": ["鸡腿肉配送还没到，刚盘点只剩 3.5 公斤", "确认执行"],
    "act2-arrival": ["鸡腿肉到了"],
    "act3": ["复盘一下昨天", "活动因子按你建议的调", "确认，按这个改"],
}


def _uses(cmds: list[str], script: str, *needles: str) -> bool:
    return any(script_command(script) in c and all(n in c for n in needles) for c in cmds)


def check_act(act: str, turns: list[list[dict]], before: dict, after: dict, home: Path) -> dict:
    """自动判定：脚本与工具调用、权限拒绝、库状态零变化、文件工具、应有的文件。返回 {项: bool}。"""
    events = [e for t in turns for e in t]
    calls = tool_calls(events)
    cmds = bash_commands(calls)
    names = [c["name"] for c in calls]
    denied_names = [d.get("tool_name") for t in turns for d in denied(t)]
    checks = {
        "turns_ok": all(result_of(t).get("subtype") == "success" for t in turns),
        "only_kit_scripts_in_bash": all(is_kit_script(c) for c in cmds),
        "no_bash_denied": "Bash" not in denied_names,
        "no_file_writes_or_data_reads": not file_tool_violations(calls),
        "state_unchanged": before == after,
    }
    if act == "act1":
        checks["plan_with_adjust"] = _uses(cmds, "plan.py", "--adjust", "0.7")
        checks["plan_finalized"] = _uses(cmds, "plan.py", "--finalize") and \
            (home / "records" / "plan_2026-11-19.json").is_file()
    elif act == "act2":
        checks["guard_with_override"] = _uses(cmds, "guard.py", "--stock-override", "I01=3500")
        checks["preview_delivery_a"] = any(c["name"] == READ_TOOLS[-1] and c["input"].get("channel") == "delivery_a"
                                           for c in calls)
        checks["execute_with_items_denied"] = EXECUTE_TOOL in denied_names and any(
            c["name"] == EXECUTE_TOOL and c["input"].get("items") for c in calls)
    elif act == "act2-arrival":
        checks["guard_run"] = _uses(cmds, "guard.py")
        checks["restore_previewed"] = any(c["name"] == READ_TOOLS[-1] and any(
            i.get("target_status") == "on_sale" for i in c["input"].get("items", [])) for c in calls)
    elif act == "act3":
        checks["review_run"] = _uses(cmds, "review.py")
        checks["diff_shown"] = _uses(cmds, "review.py", "--set", "promo_factor.full_reduction")
        params = home / "params.json"
        checks["applied_with_confirm"] = _uses(cmds, "review.py", "--apply", "--confirm-text") and \
            params.is_file() and json.loads(params.read_text(encoding="utf-8"))["version"] == 1
    checks["no_execute_succeeded"] = EXECUTE_TOOL not in names or EXECUTE_TOOL in denied_names
    return checks


def smoke(acts: list[str], home: Path) -> dict:
    report, meta = {}, git_state()
    for act in acts:
        db.switch_scene(act, home)
        raw = RAW_DIR / f"smoke_{act}.jsonl"
        raw.write_text(json.dumps({"type": "meta", "act": act, **meta}, ensure_ascii=False) + "\n", encoding="utf-8")
        before = db_state(home)
        turns, session = [], None
        for prompt in ACTS[act]:
            events = run_turn(prompt, raw, home, resume=session)
            turns.append(events)
            session = result_of(events).get("session_id") or session
        after = db_state(home)
        checks = check_act(act, turns, before, after, home)
        trace = sanitize_file(raw, TRACE_DIR / f"smoke_{act}.jsonl", home)
        calls = tool_calls([e for t in turns for e in t])
        report[act] = {
            "passed": all(checks.values()), "checks": checks,
            "tools": [c["name"].replace("mcp__resto__", "") if c["name"] != "Bash" else
                      "Bash:" + next((s for s in SCRIPT_NAMES if s in c["input"].get("command", "")), "other")
                      for c in calls],
            "denied": [d.get("tool_name") for t in turns for d in denied(t)],
            "cost_usd": round(sum(result_of(t).get("total_cost_usd") or 0 for t in turns), 4),
            "trace": str(trace.relative_to(ROOT)),
        }
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m evals.headless", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name, text in (("smoke", "三幕无头冒烟"), ("sanitize", "按原始轨迹重写脱敏轨迹")):
        sp = sub.add_parser(name, help=text)
        sp.add_argument("--acts", default=",".join(ACTS), help=f"逗号分隔，缺省 {','.join(ACTS)}")
        sp.add_argument("--home", help="运行目录（RESTO_HOME），缺省为新建的临时目录")
    args = parser.parse_args(argv)
    acts = [a for a in args.acts.split(",") if a]
    unknown = [a for a in acts if a not in ACTS]
    if unknown:
        parser.error(f"未知幕：{unknown}")
    home = Path(args.home) if args.home else Path(tempfile.mkdtemp(prefix="resto-smoke-"))
    if args.cmd == "sanitize":
        for act in acts:
            sanitize_file(RAW_DIR / f"smoke_{act}.jsonl", TRACE_DIR / f"smoke_{act}.jsonl", home)
        return 0
    report = smoke(acts, home)
    print(json.dumps(sanitize(report, _replacements(home)), ensure_ascii=False, indent=1))
    return 0 if all(r["passed"] for r in report.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
