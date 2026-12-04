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
