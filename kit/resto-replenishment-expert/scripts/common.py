"""计算脚本的公共部分（《方案设计》5.6）：常量与参数、主数据校验、实盘覆盖、自检、命令行外壳、CSV 与 HTML 渲染、运行记录。

兼容 Python 3.9+，只用标准库。

- 标准输出只打印一段摘要 JSON：{"ok": bool, "data": {...} | null, "error": {"code", "message"} | null}，不超过 2 KB。
- 退出码：0 成功；2 自检不通过（SELF_CHECK_FAILED，error.failed 列出未通过项）；3 输入无效或缺数据（DataError 的错误码）；
  1 其他（INTERNAL）。
- 运行时目录 RESTO_HOME（缺省 ./data/runtime）：params.json、records/、exports/。
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import math
import os
import sqlite3
import sys
import traceback
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from datasource import CLOSE_TIME, DataError, SEGMENTS, default_db_path

CHANNELS = ("dine_in", "delivery_a", "delivery_b")
DELIVERY = ("delivery_a", "delivery_b")
SEGMENT_ORDER = ("lunch", "dinner")
ORDER_TIME = "21:30"  # 收市后要货时点
ARRIVAL_TIME = "08:00"  # 次日到货时点；到货周期统一 1 天
EPS = 1e-9
ADJUST_BOUNDS = (0.5, 1.5)  # 护栏常量，不经 --set 修改
HARD_BOUNDS = (0.2, 3.0)
PENALTIES = (10, 25, 50)
MAIN_PENALTY = 25
SUMMARY_MAX_BYTES = 2048
FOOTER = "个人作品｜非官方｜合成数据"

DEFAULT_PARAMS: Dict[str, Any] = {
    "promo_factor.full_reduction": 1.5,
    "promo_factor.dish_discount": 1.6,
    "rain_factor.dine_in": 0.75,
    "rain_factor.delivery": 1.25,
    "sellout_threshold": 3,
    "restore_margin": 1.1,
}
# 可经 review.py --set 修改的键：(类型, 下限, 上限)
SETTABLE: Dict[str, Tuple[type, float, Optional[float]]] = {
    "promo_factor.full_reduction": (float, 0.2, 3.0),
    "promo_factor.dish_discount": (float, 0.2, 3.0),
    "rain_factor.dine_in": (float, 0.2, 3.0),
    "rain_factor.delivery": (float, 0.2, 3.0),
    "sellout_threshold": (int, 1, None),
    "restore_margin": (float, 1.0, 2.0),
}

Row = Dict[str, Any]


# ---------- 日期与数字 ----------

def shift_date(d: str, n: int) -> str:
    """d 须严格为 YYYY-MM-DD（3.9 与 3.11 行为一致，不接受 2026-11-9 等写法），否则抛 ValueError。"""
    day = datetime.strptime(d, "%Y-%m-%d")
    if day.strftime("%Y-%m-%d") != d:
        raise ValueError(f"日期格式应为 YYYY-MM-DD：{d!r}")
    return (day + timedelta(days=n)).strftime("%Y-%m-%d")


def r2(x: Optional[float]) -> Optional[float]:
    return None if x is None else round(x + 0.0, 2)


def ge(a: float, b: float) -> bool:
    """a ≥ b，带 1e-9 相对容差：阈值比较不因浮点误差（如 1500 × 1.1 = 1650.0000000000002）翻转。"""
    return a >= b - EPS * max(1.0, abs(b))


def exceeds(x: float, threshold: float) -> bool:
    """x 严格大于阈值，恰好等于（含浮点误差）不算。"""
    return x > threshold + EPS


def round_half_up(x: float, nd: int = 2) -> float:
    from decimal import ROUND_HALF_UP, Decimal
    return float(Decimal(repr(x)).quantize(Decimal(1).scaleb(-nd), rounding=ROUND_HALF_UP))


def merged_params(params: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """缺省参数与传入参数合并（回测可只传要改的键）。"""
    return {**DEFAULT_PARAMS, **(params or {})}


def floor_eps(x: float) -> int:
    """向下取整，加 1e-9 容差吸收浮点误差（5.4）。"""
    return int(math.floor(x + EPS))


def fmt_qty(qty: float, unit: str) -> str:
    """数值表达规范：超过 1000 g 换算为 kg 保留 1 位；鸡蛋等按个数用「枚」。"""
    if unit == "pcs":
        return f"{qty:.0f} 枚" if abs(qty - round(qty)) < EPS else f"{qty:.1f} 枚"
    return f"{qty / 1000:.1f} kg" if qty > 1000 else f"{qty:.0f} g"


# ---------- 运行时目录、参数与版本 ----------

def runtime_dir() -> Path:
    return default_db_path().parent


def params_path(home: Optional[Path] = None) -> Path:
    return (home or runtime_dir()) / "params.json"


def _read_params_file(home: Optional[Path]) -> Dict[str, Any]:
    path = params_path(home)
    if not path.is_file():
        return {"version": 0, "values": {}, "history": []}
    def invalid(why: str) -> DataError:
        return DataError("DATA_INVALID", f"params.json 格式不合规：{why}")
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as e:
        raise invalid(f"不是合法 JSON（{e}）") from None
    if not isinstance(doc, dict):
        raise invalid("顶层应为对象")
    version = doc.get("version")
    if not isinstance(version, int) or isinstance(version, bool) or version < 0:
        raise invalid("version 应为非负整数")
    if not isinstance(doc.get("values"), dict):
        raise invalid("values 应为对象")
    if not isinstance(doc.setdefault("history", []), list):
        raise invalid("history 应为列表")
    for k, v in doc["values"].items():
        try:
            _check_param(k, v)
        except DataError as e:
            raise invalid(e.message) from None
    return doc


def load_params(home: Optional[Path] = None) -> Tuple[Dict[str, Any], int]:
    """返回（参数，版本号）。没有 params.json 时为缺省值、版本 0。"""
    doc = _read_params_file(home)
    return {**DEFAULT_PARAMS, **doc["values"]}, doc["version"]


def _check_param(key: str, value: Any) -> Any:
    if key not in SETTABLE:
        raise DataError("BAD_ARGS", f"参数 {key} 不可修改；可改：{', '.join(SETTABLE)}")
    typ, lo, hi = SETTABLE[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise DataError("BAD_ARGS", f"参数 {key} 应为数值：{value!r}")
    if typ is int and value != int(value):
        raise DataError("BAD_ARGS", f"参数 {key} 应为整数：{value!r}")
    if value < lo or (hi is not None and value > hi):
        raise DataError("BAD_ARGS", f"参数 {key} 超出范围 [{lo}, {hi if hi is not None else '∞'}]：{value!r}")
    return typ(value)


def parse_sets(items: Sequence[str]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for item in items:
        key, eq, raw = item.partition("=")
        key = key.strip()
        if not eq or not key:
            raise DataError("BAD_ARGS", f"--set 格式应为 key=value：{item!r}")
        if key in out:
            raise DataError("BAD_ARGS", f"--set 重复：{key}")
        try:
            value = float(raw)
        except ValueError:
            raise DataError("BAD_ARGS", f"参数 {key} 应为数值：{raw!r}") from None
        out[key] = _check_param(key, value)
    return out


def diff_params(sets: Dict[str, Any], home: Optional[Path] = None) -> Tuple[List[Row], int]:
    params, version = load_params(home)
    return [{"key": k, "old": params[k], "new": v} for k, v in sets.items()], version


def apply_params(sets: Dict[str, Any], confirm_text: str, at: str, home: Optional[Path] = None) -> Row:
    """店长确认后写入：版本号加一并保留历史。"""
    if not (confirm_text or "").strip():
        raise DataError("BAD_ARGS", "--apply 需要 --confirm-text（店长确认原话）")
    doc = _read_params_file(home)
    params = {**DEFAULT_PARAMS, **doc["values"]}
    diff = [{"key": k, "old": params[k], "new": v} for k, v in sets.items()]
    version = doc["version"] + 1
    doc["values"].update(sets)
    doc["version"] = version
    doc["history"].append({"version": version, "at": at, "confirm_text": confirm_text.strip(), "changes": diff})
    write_json(params_path(home), doc)
    return {"version_from": version - 1, "version_to": version, "diff": diff}


# ---------- 主数据 ----------

def load_master(ds: Any) -> Row:
    """菜品、配方、原料。在售菜品（dishes 全部）缺配方 → RECIPE_MISSING；配方引用的原料缺主数据 → INGREDIENT_MISSING。"""
    dishes = {d["dish_id"]: d for d in ds.dishes()}
    ingredients = {i["ingredient_id"]: i for i in ds.ingredients()}
    recipes: Dict[str, Dict[str, float]] = {}
    for r in ds.recipes():
        recipes.setdefault(r["dish_id"], {})[r["ingredient_id"]] = float(r["qty"])
    if not dishes:
        raise DataError("DB_NOT_READY", "没有菜品主数据")
    missing = sorted(d for d in dishes if d not in recipes)
    if missing:
        names = "、".join(f"{d} {dishes[d]['name']}" for d in missing)
        raise DataError("RECIPE_MISSING", f"在售菜品缺配方：{names}")
    unknown = sorted({i for r in recipes.values() for i in r if i not in ingredients})
    if unknown:
        raise DataError("INGREDIENT_MISSING", f"配方引用的原料缺主数据：{'、'.join(unknown)}")
    return {"dishes": dishes, "recipes": {d: recipes[d] for d in dishes}, "ingredients": ingredients}


def unit_checks(master: Row, checks: "Checks") -> None:
    """单位一致：原料单位只有 g、pcs；按个计的原料，配方用量和包装规格都是整数。"""
    for iid, ing in master["ingredients"].items():
        checks.add(f"unit:{iid}", ing["unit"] in ("g", "pcs"))
        if ing["unit"] == "pcs":
            checks.add(f"unit_pack:{iid}", float(ing["pack_size"]).is_integer())
            for d, rec in master["recipes"].items():
                if iid in rec:
                    checks.add(f"unit_recipe:{d}:{iid}", float(rec[iid]).is_integer())


# ---------- 实盘覆盖 ----------

def parse_stock_override(items: Sequence[str], ingredients: Dict[str, Row]) -> Dict[str, float]:
    """--stock-override I01=3500（单位同原料：g 或个）。"""
    out: Dict[str, float] = {}
    for item in items or ():
        iid, eq, raw = item.partition("=")
        iid = iid.strip()
        if not eq or not iid:
            raise DataError("BAD_ARGS", f"--stock-override 格式应为 原料编号=数量：{item!r}")
        if iid not in ingredients:
            raise DataError("BAD_ARGS", f"没有原料 {iid}")
        if iid in out:
            raise DataError("BAD_ARGS", f"--stock-override 重复：{iid}")
        try:
            qty = float(raw)
        except ValueError:
            raise DataError("BAD_ARGS", f"实盘数量应为数值：{raw!r}") from None
        if not math.isfinite(qty) or qty < 0:
            raise DataError("BAD_ARGS", f"实盘数量不能为负：{item!r}")
        if ingredients[iid]["unit"] == "pcs" and not qty.is_integer():
            raise DataError("BAD_ARGS", f"{iid} 按个计，实盘数量应为整数：{raw!r}")
        out[iid] = qty
    return out


def _lot_order(lot: Row) -> Tuple[str, str]:
    return lot["expiry_date"], lot["lot_id"]


def in_use_at(lot: Row, as_of: str) -> bool:
    """as_of 时仍可用：到期日晚于当天，或到期日为当天且未到收市（到期批次当日收市报废）。"""
    day, hm = as_of[:10], as_of[11:16]
    return lot["expiry_date"] > day or (lot["expiry_date"] == day and hm < CLOSE_TIME)


def apply_stock_override(lots: List[Row], overrides: Dict[str, float], ingredients: Dict[str, Row],
                         as_of: str) -> List[Row]:
    """口头实盘覆盖账面（5.3）：只作用于 as_of 时仍可用的在库批次。

    实盘低于账面时从最早批次起扣减差额；高于账面时差额记入最新批次；没有在库批次时记为当天入库的新批次。
    返回新的批次列表（不修改入参），被调整的批次标 override=True。
    """
    today = as_of[:10]
    out = [dict(l) for l in lots]
    for iid, actual in overrides.items():
        book_lots = sorted((l for l in out if l["ingredient_id"] == iid and l["state"] == "on_hand"
                            and in_use_at(l, as_of)), key=_lot_order)
        diff = actual - sum(l["qty"] for l in book_lots)
        if diff < 0:
            need = -diff
            for l in book_lots:
                take = min(l["qty"], need)
                if take > 0:
                    l["qty"] -= take
                    l["override"] = True
                    need -= take
        elif diff > 0:
            if book_lots:
                book_lots[-1]["qty"] += diff
                book_lots[-1]["override"] = True
            else:
                shelf = int(ingredients[iid]["shelf_life_days"])
                out.append({"lot_id": f"OVERRIDE-{iid}", "ingredient_id": iid, "qty": diff,
                            "expiry_date": shift_date(today, shelf - 1), "state": "on_hand", "eta": None,
                            "received_at": None, "remark": "", "overdue": False, "override": True})
    return out


# ---------- 自检与命令行外壳 ----------

class SelfCheckFailed(Exception):
    def __init__(self, failed: List[str]):
        super().__init__("自检不通过：" + "、".join(failed))
        self.failed = failed


class Checks:
    """收集自检项；raise_if_failed() 在写文件之前调用。"""

    def __init__(self) -> None:
        self.failed: List[str] = []
        self.count = 0

    def add(self, name: str, ok: bool) -> None:
        self.count += 1
        if not ok:
            self.failed.append(name)

    def non_negative(self, name: str, *values: Optional[float]) -> None:
        self.add(f"non_negative:{name}", all(v is None or v >= -EPS for v in values))

    def close(self, name: str, a: float, b: float, tol: float = 1e-6) -> None:
        self.add(name, abs(a - b) <= tol * max(1.0, abs(a), abs(b)))

    def raise_if_failed(self) -> None:
        if self.failed:
            raise SelfCheckFailed(self.failed)


class ArgParser(argparse.ArgumentParser):
    """参数错误按输入无效处理（退出码 3，输出 JSON），不用 argparse 缺省的退出码 2。"""

    def __init__(self, **kw: Any):
        kw.setdefault("formatter_class", argparse.RawDescriptionHelpFormatter)
        kw.setdefault("allow_abbrev", False)  # 不接受 --fin 之类的前缀缩写，轨迹里的参数名保持完整
        super().__init__(**kw)

    def error(self, message: str) -> None:  # type: ignore[override]
        raise DataError("BAD_ARGS", message)


def _dump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def summary_size(data: Row) -> int:
    """标准输出的字节数（含末尾换行）。"""
    return len(_dump({"ok": True, "data": data, "error": None}).encode("utf-8")) + 1


def fit_summary(data: Row, optional: Sequence[str]) -> Row:
    """摘要超过 2 KB 时，按顺序省略可省字段（"a" 或 "a.b"；详情在导出文件或卡片中），省略项列在 omitted；
    仍超出则自检不通过。须在写文件之前调用。"""
    omitted: List[str] = []
    for key in optional:
        if summary_size(data) <= SUMMARY_MAX_BYTES:
            break
        parent, _, leaf = key.rpartition(".")
        holder = data.get(parent) if parent else data
        if isinstance(holder, dict) and leaf in holder:
            holder.pop(leaf)
            omitted.append(key)
            data["omitted"] = omitted  # 计入 omitted 本身的长度
    if summary_size(data) > SUMMARY_MAX_BYTES:
        raise SelfCheckFailed([f"summary_size:{summary_size(data)}"])
    return data


def run_cli(main: Callable[[Optional[List[str]]], Row], argv: Optional[List[str]] = None) -> int:
    """执行 main(argv) → data，按约定打印摘要 JSON 并返回退出码。"""
    try:
        data = main(argv)
        if summary_size(data) > SUMMARY_MAX_BYTES:
            raise SelfCheckFailed([f"summary_size:{summary_size(data)}"])
        print(_dump({"ok": True, "data": data, "error": None}))
        return 0
    except DataError as e:
        return _fail(e.code, e.message, 3)
    except SelfCheckFailed as e:
        return _fail("SELF_CHECK_FAILED", "自检不通过：" + "、".join(e.failed[:20]), 2, failed=e.failed[:20])
    except sqlite3.DatabaseError as e:
        return _fail("DB_NOT_READY", f"数据库不可用或未初始化（{type(e).__name__}）", 3)
    except Exception as e:  # noqa: BLE001 —— 其余异常统一为退出码 1
        if os.environ.get("RESTO_DEBUG") == "1":
            traceback.print_exc(file=sys.stderr)
        detail = e.strerror if isinstance(e, OSError) and e.strerror else ""  # 不带文件路径
        return _fail("INTERNAL", f"{type(e).__name__}" + (f"：{detail}" if detail else ""), 1)


ERROR_MESSAGE_MAX = 300


def _fail(code: str, message: str, exit_code: int, **extra: Any) -> int:
    message = message if len(message) <= ERROR_MESSAGE_MAX else message[:ERROR_MESSAGE_MAX] + "…"
    print(_dump({"ok": False, "data": None, "error": {"code": code, "message": message, **extra}}))
    return exit_code


# ---------- 文件 ----------

def exports_dir(home: Optional[Path] = None) -> Path:
    return (home or runtime_dir()) / "exports"


def records_dir(home: Optional[Path] = None) -> Path:
    return (home or runtime_dir()) / "records"


def _atomic_write(path: Path, text: str, encoding: str = "utf-8") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding=encoding)
    os.replace(tmp, path)
    return path


def display_path(path: Path) -> str:
    """摘要里的文件路径，不带本机绝对路径（执行轨迹要脱敏）：在当前目录下给相对路径，否则相对 RESTO_HOME。"""
    p = Path(path).resolve()
    for base, prefix in ((Path.cwd(), ""), (runtime_dir(), "$RESTO_HOME/")):
        try:
            return prefix + str(p.relative_to(base.resolve()))
        except ValueError:
            continue
    return p.name


def write_json(path: Path, obj: Any) -> Path:
    return _atomic_write(path, json.dumps(obj, ensure_ascii=False, indent=1) + "\n")


def write_csv(path: Path, header: Sequence[str], rows: Iterable[Sequence[Any]]) -> Path:
    """UTF-8 带 BOM，便于表格软件直接打开中文。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        for r in rows:
            w.writerow([_csv_cell(v) for v in r])
    os.replace(tmp, path)
    return path


def _csv_cell(v: Any) -> Any:
    """空值写空串；以 = + - @ 开头的文本前加 '，防止表格软件当作公式执行。"""
    if v is None:
        return ""
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@"):
        return "'" + v
    return v


def record_path(target_date: str, home: Optional[Path] = None) -> Path:
    return records_dir(home) / f"plan_{target_date}.json"


def read_record(target_date: str, dish_ids: Sequence[str], home: Optional[Path] = None) -> Optional[Row]:
    """读取要货确认时写入的运行记录（预测、调整、要货行）；没有时返回 None。

    预测单元格须覆盖「全部菜品 × 两个时段 × 三个渠道」、不重复、为有限的非负数，否则报 DATA_INVALID。
    调整参数的校验由调用方用 forecast.validate_adjustments 完成。
    """
    path = record_path(target_date, home)
    if not path.is_file():
        return None

    def invalid(why: str) -> DataError:
        return DataError("DATA_INVALID", f"运行记录 {path.name} 不合规：{why}")
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as e:
        raise invalid(f"不是合法 JSON（{e}）") from None
    if not isinstance(rec, dict) or rec.get("target_date") != target_date:
        raise invalid("target_date 与文件名不符")
    if not isinstance(rec.get("forecast"), list):
        raise invalid("forecast 应为列表")
    if not isinstance(rec.setdefault("adjustments", []), list):
        raise invalid("adjustments 应为列表")
    seen = set()
    for c in rec["forecast"]:
        if not isinstance(c, dict):
            raise invalid("forecast 的元素应为对象")
        key = (c.get("segment"), c.get("dish_id"), c.get("channel"))
        if key[0] not in SEGMENTS or key[1] not in dish_ids or key[2] not in CHANNELS:
            raise invalid(f"未知的时段、菜品或渠道 {key}")
        if key in seen:
            raise invalid(f"单元格重复 {key}")
        seen.add(key)
        f = c.get("forecast")
        if isinstance(f, bool) or not isinstance(f, (int, float)) or not math.isfinite(f) or f < 0:
            raise invalid(f"预测值应为有限的非负数 {key}")
    missing = len(SEGMENTS) * len(dish_ids) * len(CHANNELS) - len(seen)
    if missing:
        raise invalid(f"缺少 {missing} 个预测单元格（须覆盖全部菜品 × 时段 × 渠道）")
    return rec


# ---------- HTML ----------

_CSS = """
:root{--fg:#1f2328;--muted:#59636e;--line:#d1d9e0;--bg:#fff;--head:#f6f8fa;--warn:#9a6700;--bad:#cf222e}
@media (prefers-color-scheme:dark){:root{--fg:#e6edf3;--muted:#9198a1;--line:#3d444d;--bg:#0d1117;--head:#151b23;--warn:#d29922;--bad:#f85149}}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.6 -apple-system,"PingFang SC","Microsoft YaHei",sans-serif}
main{max-width:960px;margin:0 auto;padding:24px 16px}
h1{font-size:20px;margin:0 0 4px}h2{font-size:16px;margin:24px 0 8px}
.sub{color:var(--muted);margin:0 0 16px}
.wrap{overflow-x:auto}
table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}
th,td{border-bottom:1px solid var(--line);padding:6px 8px;text-align:left;white-space:nowrap}
th{background:var(--head);font-weight:600}
td.num{text-align:right}
.warn{color:var(--warn)}.bad{color:var(--bad)}
footer{margin-top:32px;padding-top:12px;border-top:1px solid var(--line);color:var(--muted);font-size:12px}
"""


def esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def html_table(header: Sequence[str], rows: Iterable[Sequence[Any]], num_cols: Sequence[int] = ()) -> str:
    head = "".join(f"<th>{esc(h)}</th>" for h in header)
    body = []
    for r in rows:
        tds = "".join(f'<td class="num">{esc(v)}</td>' if i in num_cols else f"<td>{esc(v)}</td>"
                      for i, v in enumerate(r))
        body.append(f"<tr>{tds}</tr>")
    if not body:
        body.append(f'<tr><td colspan="{len(header)}">（无）</td></tr>')
    return f'<div class="wrap"><table><thead><tr>{head}</tr></thead><tbody>{"".join(body)}</tbody></table></div>'


def render_html(title: str, subtitle: str, sections: Sequence[Tuple[str, str]]) -> str:
    """sections: [(小标题, 已转义的 HTML 片段)]。所有数据值都应先经 esc() 或 html_table() 转义。"""
    parts = [f"<h2>{esc(h)}</h2>{body}" for h, body in sections]
    return ("<!DOCTYPE html>\n<html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            f"<title>{esc(title)}</title><style>{_CSS}</style></head><body><main>"
            f"<h1>{esc(title)}</h1><p class=\"sub\">{esc(subtitle)}</p>{''.join(parts)}"
            f"<footer>{esc(FOOTER)}</footer></main></body></html>\n")


def write_html(path: Path, text: str) -> Path:
    return _atomic_write(path, text)
