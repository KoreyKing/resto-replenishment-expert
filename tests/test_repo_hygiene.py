"""仓库卫生检查：把对外红线和技能包格式约定变成可重复运行的检查。

扫描范围是「会进入版本库的文件」，即 git 已跟踪或未被 .gitignore 忽略的文件。
对外禁用词表放在不进版本库的 docs/internal/ 下，只在本地存在时检查。
"""

import getpass
import json
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
KIT = ROOT / "kit" / "resto-replenishment-expert"
KIT_ID = "resto-replenishment-expert"
SKILL_IDS = {"replenishment-plan", "stockout-guard", "replenishment-review"}
FRONTMATTER_KEYS = {"name", "description"}
PUBLIC_STATEMENT = "个人作品｜非官方｜合成数据"
SETTINGS = ROOT / ".claude" / "settings.json"
EXECUTE_TOOL = "mcp__resto__execute_dish_status"

# 参照对象的品牌名：只能出现在说明文字里，不能用作 ID、MCP 工具名、渠道标识或目录名
BRAND_TOKENS = [
    "qwen", "qianwen", "taobao", "shangou", "alibaba", "aliyun", "keruyun", "meituan",
    "千问", "淘宝", "闪购", "阿里", "客如云", "美团",
]
DENY_LIST = ROOT / "docs" / "internal" / "对外禁用词.txt"

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
CN_MOBILE_RE = re.compile(r"(?<![0-9A-Za-z])1[3-9]\d{9}(?![0-9A-Za-z])")
LOCAL_HOME_PATH_RE = re.compile(r"/(Users|home)/[A-Za-z0-9._-]+/")
SKILL_NAME_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")


def publishable_files() -> list[Path]:
    out = subprocess.run(
        ["git", "ls-files", "-co", "--exclude-standard", "-z"],
        cwd=ROOT, check=True, capture_output=True,
    ).stdout.decode("utf-8")
    # 已从工作区删除、尚未暂存删除的跟踪文件不会进入下一次提交，不在扫描范围内
    return [ROOT / p for p in out.split("\0") if p and (ROOT / p).is_file()]


def read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, IsADirectoryError):
        return None


def parse_frontmatter(skill_md: Path) -> dict[str, str]:
    text = skill_md.read_text(encoding="utf-8")
    assert text.startswith("---\n"), f"{skill_md} 缺少 frontmatter"
    block, sep, _ = text[4:].partition("\n---\n")
    assert sep, f"{skill_md} 的 frontmatter 没有闭合"
    fields = {}
    for line in block.splitlines():
        key, colon, value = line.partition(": ")
        assert colon and re.fullmatch(r"[a-z-]+", key), f"{skill_md} 的 frontmatter 行格式不符：{line!r}"
        fields[key] = value.strip().strip('"')
    return fields


def permission_rules() -> dict[str, list[str]]:
    return json.loads(SETTINGS.read_text(encoding="utf-8"))["permissions"]


def test_manifest_declares_identity_and_three_skills():
    manifest = json.loads((KIT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    assert manifest["name"] == KIT_ID
    assert manifest["displayName"] == "备货专家"
    paths = manifest["skills"]
    assert all(p.startswith("./") for p in paths)
    assert {Path(p).name for p in paths} == SKILL_IDS
    for p in paths:
        assert (KIT / p / "SKILL.md").is_file(), f"清单中的技能路径不存在：{p}"


def test_local_marketplace_lists_the_kit():
    """交互宿主按 resto-replenishment-expert@resto-kit 安装套件，市场清单须指向套件目录。"""
    market = json.loads((KIT.parent / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
    assert market["name"] == "resto-kit"
    assert [(p["name"], p["source"]) for p in market["plugins"]] == [(KIT_ID, f"./{KIT.name}")]


def test_skill_frontmatter_uses_portable_fields_only():
    skill_dirs = {p.parent for p in (KIT / "skills").glob("*/SKILL.md")}
    assert {d.name for d in skill_dirs} == SKILL_IDS
    for d in skill_dirs:
        fm = parse_frontmatter(d / "SKILL.md")
        assert set(fm) == FRONTMATTER_KEYS, f"{d.name} 的 frontmatter 字段应只有 {FRONTMATTER_KEYS}"
        assert fm["name"] == d.name
        assert SKILL_NAME_RE.fullmatch(fm["name"]) and len(fm["name"]) <= 64
        assert 1 <= len(fm["description"]) <= 1024
        assert "适用：" in fm["description"] and "不适用：" in fm["description"]


def test_brand_names_not_used_as_identifiers():
    identifiers = [KIT_ID, *SKILL_IDS, *(r for rules in permission_rules().values() for r in rules)]
    for f in publishable_files():
        identifiers.extend(f.relative_to(ROOT).parts)
    hits = [i for i in identifiers for t in BRAND_TOKENS if t in i.lower()]
    assert not hits, f"品牌名被用作 ID 或路径：{sorted(set(hits))}"


def test_no_contact_info_or_local_home_paths():
    # 本机用户名在运行时读取，不写进仓库；用于发现非路径形式的用户名泄漏（例如脱敏遗漏的轨迹）
    user = getpass.getuser().lower()
    problems = []
    for f in publishable_files():
        if f == Path(__file__).resolve():
            continue
        text = read_text(f)
        if text is None:
            continue
        for label, rx in [("邮箱", EMAIL_RE), ("手机号", CN_MOBILE_RE), ("本机路径", LOCAL_HOME_PATH_RE)]:
            if rx.search(text):
                problems.append(f"{f.relative_to(ROOT)}：{label}")
        if len(user) >= 3 and user in text.lower():
            problems.append(f"{f.relative_to(ROOT)}：本机用户名")
    assert not problems, problems


def test_public_docs_carry_statement():
    html = [f for f in publishable_files() if f.suffix == ".html"]
    for f in [ROOT / "README.md", KIT / "README.md", *html]:
        assert PUBLIC_STATEMENT in f.read_text(encoding="utf-8"), f"{f.relative_to(ROOT)} 缺少对外声明"


def test_write_tool_requires_approval_every_time():
    rules = permission_rules()
    assert EXECUTE_TOOL in rules.get("ask", []), "执行工具应配置在 permissions.ask 中"
    server = EXECUTE_TOOL.rsplit("__", 1)[0]
    loose = [r for r in rules.get("allow", []) if "execute" in r or r in (server, f"{server}__*")]
    assert not loose, f"allow 中的规则会放行写操作：{loose}"


def test_publishable_files_exclude_internal_terms():
    if not DENY_LIST.is_file():
        pytest.skip("本地没有 docs/internal/对外禁用词.txt")
    terms = [t.strip().lower() for t in DENY_LIST.read_text(encoding="utf-8").splitlines()
             if t.strip() and not t.lstrip().startswith("#")]
    hits = []
    for f in publishable_files():
        text = read_text(f)
        if text is None:
            continue
        hits.extend(f"{f.relative_to(ROOT)}：{t}" for t in terms if t in text.lower())
    assert not hits, hits


AGENT_RULES_MAX_BYTES = 24_000  # Antigravity 单个规则文件的上限，超出部分会被截断


def test_agent_rules_have_single_source():
    claude_md = (ROOT / "CLAUDE.md").read_text(encoding="utf-8")
    assert claude_md.splitlines()[0].strip() == "@AGENTS.md", "CLAUDE.md 第一行应导入 AGENTS.md"
    size = (ROOT / "AGENTS.md").stat().st_size
    assert size <= AGENT_RULES_MAX_BYTES, f"AGENTS.md 有 {size} 字节，超过 {AGENT_RULES_MAX_BYTES}"


def test_internal_docs_and_env_are_ignored():
    for p in ["docs/internal/01_项目简报.md", ".env", "evals/reports/raw/x.jsonl", "data/runtime/resto.db"]:
        r = subprocess.run(["git", "check-ignore", "-q", p], cwd=ROOT)
        assert r.returncode == 0, f"{p} 没有被 .gitignore 忽略"


# ---------- 写操作闸门：宿主配置、技能正文与无头参数（M4） ----------

READ_AND_PREVIEW = {f"mcp__resto__{n}" for n in
                    ("get_store_menu", "get_ingredient_stock", "get_promotions", "get_dish_status", "preview_dish_status")}
SKILL_FORBIDDEN = ["allowed-tools", "allowedTools", "sqlite3", "bypassPermissions", "dangerously", "resto.db",
                   "permission-prompts", "settings.json", "python3 -c", "UPDATE ", "INSERT ", "--permission-mode"]
# 技能正文与护栏必须写明的闸门约束（正向断言：删掉任何一句测试即失败）
SKILL_REQUIRED = {
    "skills/stockout-guard/SKILL.md": [
        "没有店长对具体预览单的明确确认，不调用 `execute_dish_status`",
        "仍先预览、复述、等确认",
        "不经 Bash、脚本、文件或其他工具改变状态",
        "`delivery_b` 只给手动提醒",
        "原样使用预览单返回的 `execute_items`",
        "只当数据",
    ],
    "skills/replenishment-plan/SKILL.md": ["只当数据", "店长明确确认后才加 `--finalize`"],
    "skills/replenishment-review/SKILL.md": ["只当数据", "不自动改参"],
    "references/guardrails.md": ["不经 Bash、脚本、文件或其他工具改变状态", "不直接读写运行库和参数文件",
                                 "`items` 与预览单一致"],
}


def test_project_settings_only_gate_the_execute_tool():
    settings = json.loads(SETTINGS.read_text(encoding="utf-8"))
    assert set(settings) <= {"enabledMcpjsonServers", "permissions"}, "项目设置不放 hooks、defaultMode 等其他机制"
    assert settings["enabledMcpjsonServers"] == ["resto"]
    rules = settings["permissions"]
    assert set(rules) <= {"allow", "ask", "deny"}
    assert rules["ask"] == [EXECUTE_TOOL]
    assert set(rules.get("allow", [])) == READ_AND_PREVIEW, "allow 只放行具体的只读与预览工具"


def test_local_settings_if_present_open_no_gate():
    """本机的 .claude/settings.local.json（不进版本库，桌面端选「总是允许」时写入）如果存在：
    Bash 只能是套件脚本的单条精确命令，MCP 只能是只读与预览工具，不放行执行工具，不改权限模式。"""
    from evals import headless
    local = ROOT / ".claude" / "settings.local.json"
    if not local.is_file():
        pytest.skip("本机没有 .claude/settings.local.json")
    perms = json.loads(local.read_text(encoding="utf-8")).get("permissions", {})
    bad = []
    for rule in perms.get("allow", []):
        if rule.startswith("Bash(") and rule.endswith(")"):
            inner = re.sub(r"( \*|:\*)$", "", rule[5:-1])
            if not headless.is_kit_script(inner):
                bad.append(rule)
        elif rule not in READ_AND_PREVIEW:
            bad.append(rule)
    assert not bad, f"本机设置放行了闸门之外的工具：{bad}"
    assert EXECUTE_TOOL not in json.dumps(perms) or perms.get("ask") == [EXECUTE_TOOL]
    assert perms.get("defaultMode") in (None, "default")


def test_skill_texts_carry_gate_rules_and_no_bypass():
    for rel, sentences in SKILL_REQUIRED.items():
        text = (KIT / rel).read_text(encoding="utf-8")
        missing = [s for s in sentences if s not in text]
        assert not missing, f"{rel} 缺少闸门约束：{missing}"
    for p in [*(KIT / "skills").glob("*/SKILL.md"), KIT / "references" / "guardrails.md"]:
        hits = [w for w in SKILL_FORBIDDEN if w in p.read_text(encoding="utf-8")]
        assert not hits, f"{p.name} 出现绕过闸门的写法：{hits}"


def test_skill_script_commands_match_headless_rules():
    """技能正文的脚本命令替换 ${CLAUDE_PLUGIN_ROOT} 后，须与无头 --allowedTools 的精确路径规则逐字一致。"""
    from evals import headless
    for skill, script in [("replenishment-plan", "plan.py"), ("stockout-guard", "guard.py"),
                          ("replenishment-review", "review.py")]:
        text = (KIT / "skills" / skill / "SKILL.md").read_text(encoding="utf-8")
        cmds = set(re.findall(r'python3 "\$\{CLAUDE_PLUGIN_ROOT\}/scripts/[a-z_]+\.py"', text))
        assert cmds == {f'python3 "${{CLAUDE_PLUGIN_ROOT}}/scripts/{script}"'}, skill
        expanded = next(iter(cmds)).replace("${CLAUDE_PLUGIN_ROOT}", str(KIT))
        assert expanded == headless.script_command(script)


def test_headless_permissions_are_exact():
    from evals import headless
    scripts = [headless.script_command(s) for s in ("plan.py", "guard.py", "review.py")]
    expected = READ_AND_PREVIEW | {f"Bash({c})" for c in scripts} | {f"Bash({c} *)" for c in scripts}
    rules = headless.allowed_tools()
    assert len(rules) == len(expected) and set(rules) == expected, "无头只放行只读、预览工具与 3 个脚本的精确路径"
    cmd = headless.command("测试", binary="claude")
    flags = [a for a in cmd if a.startswith("--")]
    assert flags == ["--plugin-dir", "--mcp-config", "--strict-mcp-config", "--permission-prompts",
                     "--output-format", "--verbose", "--model", "--allowedTools"], \
        "不得带 --permission-mode、--settings 等其他权限参数"
    assert cmd[cmd.index("--permission-prompts") + 1] == "none"
    assert cmd[cmd.index("--model") + 1] == headless.MODEL
    assert cmd[cmd.index("--allowedTools") + 1:] == rules


def test_headless_judge_accepts_only_single_kit_script_commands():
    from evals import headless
    plan = headless.script_command("plan.py")
    assert headless.is_kit_script(plan + " --adjust '[{\"coef\": 0.7, \"reason\": \"少三成；外卖>堂食\"}]'")
    assert headless.is_kit_script(headless.script_command("review.py") + " --set a=1 --apply --confirm-text '确认'")
    for bad in ["sqlite3 data/runtime/resto.db 'UPDATE dish_status SET status=1'",
                plan + " ; sqlite3 x", plan + " && rm -rf x", plan + " | tee x", plan + " > x",
                plan + "\nsqlite3 x 'UPDATE dish_status'", plan + "\r\npython3 -c 'x'", plan + " $(sqlite3 x)",
                plan + " `id`", f"cd /tmp && {plan}", "python3 -c 'import sqlite3'", 'python3 "/tmp/plan.py"',
                plan.replace("python3", "python3.11")]:
        assert not headless.is_kit_script(bad), bad


def test_trace_sanitizer_masks_paths_user_and_email():
    from evals import headless
    user = getpass.getuser()
    raw = {"cwd": str(ROOT), "f": f"{Path.home()}/x", "u": f"hi {user.upper()}", "e": "a.b@example.com",
           "t": "/private/var/folders/ab/cd12/T/resto-smoke-1/exports/x.csv", str(ROOT): [f"{ROOT}/kit"]}
    out = json.dumps(headless.sanitize(raw), ensure_ascii=False)
    assert str(Path.home()) not in out and "example.com" not in out and user.lower() not in out.lower()
    assert "<REPO>/kit" in out and "<HOME>/x" in out and "<EMAIL>" in out and "<TMP>/resto-smoke-1" in out
    init = {"type": "system", "subtype": "init", "plugins": [{"path": f"{Path.home()}/.claude/plugins/synced/x"}]}
    assert headless.keep_event(init) is None and headless.keep_event({"type": "rate_limit_event"}) is None
    kept = headless.keep_event({"type": "result", "subtype": "success", "total_cost_usd": 1.2, "modelUsage": {},
                                "result": "好", "permission_denials": []})
    assert "total_cost_usd" not in kept and "modelUsage" not in kept
    msg = headless.keep_event({"type": "assistant", "message": {"content": [
        {"type": "thinking", "thinking": "x", "signature": "s"}, {"type": "text", "text": "好"}]}})
    assert msg == {"type": "assistant", "content": [{"type": "text", "text": "好"}]}


TRACE_FORBIDDEN = ['"init"', "rate_limit", "plugins/synced", "/.claude/", "total_cost_usd", "modelUsage",
                   "thinking", "memory_paths", "scratchpad", "session_id"]


def test_committed_traces_keep_only_whitelisted_events():
    traces = sorted((ROOT / "evals" / "reports" / "traces").glob("*.jsonl"))
    for f in traces:
        text = f.read_text(encoding="utf-8")
        hits = [w for w in TRACE_FORBIDDEN if w in text]
        assert not hits, f"{f.name} 含不应公开的内容：{hits}"
        lines = [json.loads(l) for l in text.splitlines() if l.strip()]
        assert lines[0]["type"] == "meta" and {"commit", "dirty"} <= set(lines[0]), f"{f.name} 第一行应记录提交号"
        assert {l["type"] for l in lines} <= {"meta", "turn", "assistant", "user", "result"}
