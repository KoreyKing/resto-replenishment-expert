"""SQLite 建表与装载（《方案设计》4.1）。只用标准库。

- build()：把一个种子的生成器输出装入 SQLite；演示用文件库，回测用内存库。
- build_small()：单元测试的小数据建库入口，只写入给定的表和 meta。
- 命令行：uv run python -m connector.db load --seed 42，写入 $RESTO_HOME/resto.db（缺省 data/runtime/）。
- 演示切面（《方案设计》6）：uv run python -m connector.db scene <切面>。切面 = 种子 42 + connector/scenes.json 的叠加；
  同时删除 params.json（回到版本 0）、清空 exports/，并把 records/ 换成该切面自带的运行记录。

日期存 YYYY-MM-DD，业务时刻存 YYYY-MM-DD HH:MM，由 CHECK 约束保证，
所以字符串比较即时间先后（datasource 依赖这一点）。预览单的有效期按真实时钟计，不受此约束。
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "data" / "generator" / "config.json"
SYNTHETIC = ROOT / "data" / "synthetic"
SCENES_PATH = Path(__file__).resolve().parent / "scenes.json"
KIT_SCRIPTS = ROOT / "kit" / "resto-replenishment-expert" / "scripts"
TS_FORMAT = "%Y-%m-%d %H:%M"

CHANNELS = "('dine_in', 'delivery_a', 'delivery_b')"
STATUSES = "('on_sale', 'limited', 'sold_out')"
_D = "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]"


def is_date(col: str, nullable: bool = False) -> str:
    return f"CHECK ({col} GLOB '{_D}'{f' OR {col} IS NULL' if nullable else ''})"


def is_ts(col: str, nullable: bool = False) -> str:
    return f"CHECK ({col} GLOB '{_D} [0-2][0-9]:[0-5][0-9]'{f' OR {col} IS NULL' if nullable else ''})"


SCHEMA = f"""
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE dishes (
  dish_id TEXT PRIMARY KEY, name TEXT NOT NULL,
  margin_dine_in REAL NOT NULL, margin_delivery_a REAL NOT NULL, margin_delivery_b REAL NOT NULL);
CREATE TABLE recipes (
  dish_id TEXT NOT NULL, ingredient_id TEXT NOT NULL, qty REAL NOT NULL CHECK (qty > 0),
  PRIMARY KEY (dish_id, ingredient_id));
CREATE TABLE ingredients (
  ingredient_id TEXT PRIMARY KEY, name TEXT NOT NULL, unit TEXT NOT NULL CHECK (unit IN ('g', 'pcs')),
  shelf_life_days INTEGER NOT NULL CHECK (shelf_life_days >= 1),
  safety_stock_days REAL NOT NULL CHECK (safety_stock_days >= 0),
  unit_cost REAL NOT NULL CHECK (unit_cost >= 0), source TEXT NOT NULL CHECK (source IN ('dc', 'direct')),
  supplier TEXT NOT NULL, pack_size REAL NOT NULL CHECK (pack_size > 0),
  moq_packs INTEGER NOT NULL CHECK (moq_packs >= 1));
CREATE TABLE lots (
  lot_id TEXT PRIMARY KEY, ingredient_id TEXT NOT NULL, qty REAL NOT NULL CHECK (qty >= 0),
  expiry_date TEXT NOT NULL {is_date("expiry_date")},
  state TEXT NOT NULL CHECK (state IN ('on_hand', 'in_transit')),
  eta TEXT {is_ts("eta", True)}, received_at TEXT {is_ts("received_at", True)}, remark TEXT NOT NULL DEFAULT '');
CREATE TABLE sales (
  date TEXT NOT NULL {is_date("date")}, segment TEXT NOT NULL CHECK (segment IN ('lunch', 'dinner')),
  dish_id TEXT NOT NULL, channel TEXT NOT NULL CHECK (channel IN {CHANNELS}),
  sold INTEGER NOT NULL CHECK (sold >= 0), lost INTEGER NOT NULL DEFAULT 0 CHECK (lost >= 0),
  cancelled INTEGER NOT NULL DEFAULT 0 CHECK (cancelled >= 0 AND cancelled <= lost),
  PRIMARY KEY (date, segment, dish_id, channel));
CREATE TABLE promotions (
  promo_id TEXT PRIMARY KEY, type TEXT NOT NULL CHECK (type IN ('full_reduction', 'dish_discount')),
  channel TEXT NOT NULL CHECK (channel = 'delivery_a'), start_date TEXT NOT NULL {is_date("start_date")},
  end_date TEXT NOT NULL {is_date("end_date")}, dish_ids TEXT NOT NULL,
  published_at TEXT NOT NULL {is_ts("published_at")});
CREATE TABLE calendar (
  date TEXT PRIMARY KEY {is_date("date")}, rain_forecast INTEGER NOT NULL CHECK (rain_forecast IN (0, 1)),
  rain_actual INTEGER NOT NULL CHECK (rain_actual IN (0, 1)));
CREATE TABLE waste (
  date TEXT NOT NULL {is_date("date")}, ingredient_id TEXT NOT NULL, lot_id TEXT NOT NULL,
  qty REAL NOT NULL CHECK (qty >= 0));
CREATE TABLE dish_status (
  dish_id TEXT NOT NULL, channel TEXT NOT NULL CHECK (channel IN {CHANNELS}),
  status TEXT NOT NULL CHECK (status IN {STATUSES}), limit_qty INTEGER CHECK (limit_qty >= 1),
  reason TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL {is_ts("updated_at")}, updated_by TEXT NOT NULL,
  PRIMARY KEY (dish_id, channel), CHECK ((status = 'limited') = (limit_qty IS NOT NULL)));
CREATE TABLE previews (
  preview_id TEXT PRIMARY KEY, created_at TEXT NOT NULL, expires_at TEXT NOT NULL,
  items_json TEXT NOT NULL, state_hash TEXT NOT NULL, status TEXT NOT NULL, result_json TEXT);
CREATE TABLE audit_log (
  at TEXT NOT NULL {is_ts("at")}, preview_id TEXT NOT NULL, dish_id TEXT NOT NULL, channel TEXT NOT NULL,
  from_status TEXT NOT NULL, to_status TEXT NOT NULL, limit_qty INTEGER, confirm_text TEXT NOT NULL);
"""

# 从 CSV 装载时的列类型；未列出的列按文本处理，空串视为 NULL
NUMERIC = {
    "sales": {"sold": int, "lost": int, "cancelled": int},
    "calendar": {"rain_forecast": int, "rain_actual": int},
    "lots": {"qty": float},
}
SEED_FILES = {"sales": "sales.csv", "promotions": "promotions.csv", "calendar": "calendar.csv", "lots": "lots_init.csv"}


def load_config(path: Path = CONFIG_PATH) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def runtime_dir() -> Path:
    return Path(os.environ.get("RESTO_HOME") or Path.cwd() / "data" / "runtime")


def _open(path: str | Path) -> tuple[sqlite3.Connection, Path | None]:
    """建表。内存库返回 (conn, None)；文件库先写同目录临时文件，返回 (conn, 目标路径)，由 _finish 原子替换。"""
    if str(path) == ":memory:":
        conn = sqlite3.connect(":memory:")
        conn.executescript(SCHEMA)
        return conn, None
    final = Path(path)
    final.parent.mkdir(parents=True, exist_ok=True)
    tmp = _tmp_path(final)
    if tmp.exists():
        tmp.unlink()
    conn = sqlite3.connect(tmp)
    conn.executescript(SCHEMA)
    return conn, final


def _tmp_path(final: Path) -> Path:
    return final.with_name(final.name + ".tmp")


def _finish(conn: sqlite3.Connection, final: Path | None) -> sqlite3.Connection:
    conn.commit()
    if final is None:
        return conn
    conn.close()
    os.replace(_tmp_path(final), final)
    return sqlite3.connect(final)


def insert(conn: sqlite3.Connection, table: str, rows: list[dict]) -> None:
    if not rows:
        return
    cols = list(rows[0])
    sql = f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})"
    conn.executemany(sql, [tuple(r[c] for c in cols) for r in rows])


def check_ts(value: str) -> str:
    """业务时刻必须是 YYYY-MM-DD HH:MM。"""
    try:
        if datetime.strptime(value, TS_FORMAT).strftime(TS_FORMAT) == value:
            return value
    except ValueError:
        pass
    raise ValueError(f"时刻格式应为 YYYY-MM-DD HH:MM：{value!r}")


def default_now(cfg: dict) -> str:
    """种子库的缺省业务时点：评测期第一次要货决策，即评测期前一天的要货时刻。"""
    first = date.fromisoformat(cfg["periods"]["eval"][0]) - timedelta(days=1)
    return f"{first.isoformat()} {cfg['store']['order_time']}"


def set_meta(conn: sqlite3.Connection, meta: dict) -> None:
    if "now" in meta:
        check_ts(meta["now"])
    insert(conn, "meta", [{"key": k, "value": str(v)} for k, v in meta.items()])


def load_master(conn: sqlite3.Connection, cfg: dict) -> None:
    ratio = cfg["delivery_margin_ratio"]
    insert(conn, "dishes", [
        {"dish_id": d["dish_id"], "name": d["name"], "margin_dine_in": d["margin_dine_in"],
         "margin_delivery_a": round(d["margin_dine_in"] * ratio, 2),
         "margin_delivery_b": round(d["margin_dine_in"] * ratio, 2)} for d in cfg["dishes"]])
    insert(conn, "recipes", [{"dish_id": d["dish_id"], "ingredient_id": i, "qty": q}
                             for d in cfg["dishes"] for i, q in d["recipe"].items()])
    keys = ["ingredient_id", "name", "unit", "shelf_life_days", "safety_stock_days", "unit_cost",
            "source", "supplier", "pack_size", "moq_packs"]
    insert(conn, "ingredients", [{k: i[k] for k in keys} for i in cfg["ingredients"]])


def read_seed_csv(path: Path, table: str) -> list[dict]:
    types = NUMERIC.get(table, {})
    with path.open(encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    for r in rows:
        for k, v in r.items():
            if k in types:
                r[k] = types[k](v)
            elif v == "" and k not in ("remark",):
                r[k] = None
    return rows


def init_dish_status(conn: sqlite3.Connection, now: str) -> None:
    dish_ids = [r[0] for r in conn.execute("SELECT dish_id FROM dishes ORDER BY dish_id")]
    insert(conn, "dish_status", [
        {"dish_id": d, "channel": ch, "status": "on_sale", "limit_qty": None, "reason": "",
         "updated_at": now, "updated_by": "system"}
        for d in dish_ids for ch in ("dine_in", "delivery_a", "delivery_b")])


def build(seed_dir: str | Path, path: str | Path = ":memory:", now: str | None = None,
          cfg: dict | None = None) -> sqlite3.Connection:
    """把一个种子的输出装入 SQLite。notes.csv、events.csv 是评测用的标注，不进库。

    now 缺省为评测期第一次要货决策的时点；回测需要读评测期数据时，把 now 设到评测期末，再按 as_of 逐日读取。
    """
    seed_dir = Path(seed_dir)
    cfg = cfg or load_config()
    now = check_ts(now) if now else default_now(cfg)
    missing = [f for f in SEED_FILES.values() if not (seed_dir / f).is_file()]
    if missing:
        raise FileNotFoundError(f"{seed_dir} 缺少 {missing}；先运行 uv run python -m data.generator --seed N")
    conn, final = _open(path)
    load_master(conn, cfg)
    for table, name in SEED_FILES.items():
        insert(conn, table, read_seed_csv(seed_dir / name, table))
    set_meta(conn, {"store_name": cfg["store"]["name"], "now": now, "scene": seed_dir.name})
    init_dish_status(conn, now)
    return _finish(conn, final)


def build_small(tables: dict[str, list[dict]], meta: dict, path: str | Path = ":memory:") -> sqlite3.Connection:
    """单元测试的小数据建库入口：建全部表，只写入给定的行和 meta。"""
    conn, final = _open(path)
    for table, rows in tables.items():
        insert(conn, table, rows)
    set_meta(conn, meta)
    return _finish(conn, final)


# ---------- 演示切面（《方案设计》6） ----------

def load_scenes(path: Path = SCENES_PATH) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def resolve_scene(doc: dict, name: str, _seen: tuple = ()) -> dict:
    """切面定义，extends 链上的键逐层覆盖（浅合并）。"""
    scenes = doc["scenes"]
    if name not in scenes:
        raise ValueError(f"未知切面 {name!r}；可选：{', '.join(scenes)}")
    if name in _seen:
        raise ValueError(f"切面 extends 成环：{' → '.join((*_seen, name))}")
    spec = dict(scenes[name])
    parent = spec.pop("extends", None)
    return {**resolve_scene(doc, parent, (*_seen, name)), **spec} if parent else spec


def _shift(d: str, n: int) -> str:
    return (date.fromisoformat(d) + timedelta(days=n)).isoformat()


def _expiry(received_at: str, shelf: int) -> str:
    return _shift(received_at[:10], shelf - 1)


def _apply_base(conn: sqlite3.Connection, base: dict) -> None:
    conn.execute("DELETE FROM sales WHERE date > ?", (base["keep_sales_through"],))
    insert(conn, "promotions", base.get("promotions", []))
    for d, (fc, actual) in base.get("calendar", {}).items():
        conn.execute("UPDATE calendar SET rain_forecast = ?, rain_actual = ? WHERE date = ?", (fc, actual, d))
    for s in base.get("sales_scale", []):
        marks = ", ".join("?" * len(s["dishes"]))
        conn.execute(f"UPDATE sales SET sold = CAST(ROUND(sold * ?) AS INTEGER) WHERE date = ? AND channel = ? "
                     f"AND dish_id IN ({marks})", (s["factor"], s["date"], s["channel"], *s["dishes"]))
    for d, rows in base.get("sales", {}).items():
        insert(conn, "sales", [{"date": d, "segment": seg, "dish_id": dish, "channel": ch, "sold": sold, "lost": lost,
                                "cancelled": cancelled} for seg, dish, ch, sold, lost, cancelled in rows])


def _lots(spec: dict, records: dict, shelf: dict[str, int]) -> list[dict]:
    """在库批次：lots 给入库时刻与数量（到期日按保质期推算）；arrivals 按运行记录的要货行生成到货批次。"""
    now = spec["now"]
    out = []
    for l in spec.get("lots", []):
        rec = check_ts(l["received_at"])
        out.append({"lot_id": l["lot_id"], "ingredient_id": l["ingredient_id"], "qty": float(l["qty"]),
                    "expiry_date": l.get("expiry_date") or _expiry(rec, shelf[l["ingredient_id"]]),
                    "state": "on_hand", "eta": rec, "received_at": rec, "remark": ""})
    arr = spec.get("arrivals")
    if arr:
        rec = records[arr["record"]]
        eta = f"{rec['target_date']} {arr['time']}"
        for line in rec["order"]:
            if line["qty"] <= 0:
                continue
            iid = line["ingredient_id"]
            received = check_ts(arr.get("delayed", {}).get(iid, eta))
            arrived = received <= now
            out.append({"lot_id": f"R{rec['target_date'][5:7]}{rec['target_date'][8:]}-{iid}", "ingredient_id": iid,
                        "qty": float(line["qty"]), "expiry_date": _expiry(eta, shelf[iid]),
                        "state": "on_hand" if arrived else "in_transit", "eta": eta,
                        "received_at": received if arrived else None, "remark": ""})
    for lot in out:
        lot["remark"] = spec.get("remarks", {}).get(lot["lot_id"], lot["remark"])
    return out


def _consume(conn: sqlite3.Connection, lots: list[dict], step: dict, starts: dict[str, str]) -> list[dict]:
    """按脚本化的实际销量以 FIFO 扣减在库（先按 stock_count 校正账面），收市后到期批次记报废。

    销量超出当时可用在库即报错：切面里的实际结果必须做得出来。返回报废行。
    """
    day = step["date"]
    recipes: dict[str, dict[str, float]] = {}
    for d, i, q in conn.execute("SELECT dish_id, ingredient_id, qty FROM recipes"):
        recipes.setdefault(d, {})[i] = q

    def usable(iid: str, at: str) -> list[dict]:
        return sorted((l for l in lots if l["ingredient_id"] == iid and l["state"] == "on_hand"
                       and l["received_at"] <= at and l["expiry_date"] >= day and l["qty"] > 0),
                      key=lambda l: (l["expiry_date"], l["lot_id"]))

    for iid, counted in step.get("stock_count", {}).items():
        book = usable(iid, step["count_at"])
        if not book:
            raise ValueError(f"切面数据不自洽：{step['count_at']} 盘点 {iid} 时没有在库批次")
        diff = counted - sum(l["qty"] for l in book)
        for l in book if diff < 0 else book[-1:]:
            take = max(diff, -l["qty"])
            l["qty"] += take
            diff -= take
    for seg in step["segments"]:
        start = f"{day} {starts[seg]}"
        need: dict[str, float] = {}
        for dish, sold in conn.execute("SELECT dish_id, SUM(sold) FROM sales WHERE date = ? AND segment = ? "
                                       "GROUP BY dish_id", (day, seg)):
            for iid, q in recipes.get(dish, {}).items():
                need[iid] = need.get(iid, 0.0) + sold * q
        for iid, n in sorted(need.items()):
            for l in usable(iid, start):
                take = min(l["qty"], n)
                l["qty"] -= take
                n -= take
            if n > 1e-6:
                raise ValueError(f"切面数据不自洽：{day} {seg} 的销量需要 {iid} 比可用在库多 {n:.0f}")
    waste = []
    if step.get("close"):
        for l in [l for l in lots if l["state"] == "on_hand" and l["expiry_date"] <= day]:
            if l["qty"] > 1e-6:
                waste.append({"date": day, "ingredient_id": l["ingredient_id"], "lot_id": l["lot_id"], "qty": l["qty"]})
            lots.remove(l)
    return waste



def build_scene(name: str, path: str | Path = ":memory:", doc: dict | None = None,
                records: dict | None = None, seed_dir: Path | None = None) -> sqlite3.Connection:
    """装载切面：种子历史 + 公共叠加 + 切面自身的时点、批次、菜品状态。records 为本切面引用的运行记录。"""
    doc = doc or load_scenes()
    spec = resolve_scene(doc, name)
    cfg = load_config()
    records = records if records is not None else {k: make_record(doc, k, seed_dir) for k in spec.get("records", [])}
    now = check_ts(spec["now"])
    conn = build(seed_dir or SYNTHETIC / f"seed_{doc['seed']}", ":memory:", now=now, cfg=cfg)
    _apply_base(conn, doc["base"])
    for dish in spec.get("drop_recipes", []):
        conn.execute("DELETE FROM recipes WHERE dish_id = ?", (dish,))
    shelf = {i["ingredient_id"]: int(i["shelf_life_days"]) for i in cfg["ingredients"]}
    lots = _lots(spec, records, shelf)
    waste = []
    for step in spec.get("consume", []):
        waste += _consume(conn, lots, step, {s: v[0] for s, v in cfg["store"]["segments"].items()})
    conn.execute("DELETE FROM lots")
    insert(conn, "lots", lots)
    insert(conn, "waste", waste)
    # 库里只留切面时点已经发生的销量和报废（datasource 也按 as_of 截断，这里再去掉未来真值）
    ends = {seg: v[1] for seg, v in cfg["store"]["segments"].items()}
    conn.execute("DELETE FROM sales WHERE date || ' ' || CASE segment WHEN 'lunch' THEN ? ELSE ? END > ?",
                 (ends["lunch"], ends["dinner"], now))
    conn.execute("DELETE FROM waste WHERE date || ' ' || ? > ?", (cfg["store"]["close_time"], now))
    for s in spec.get("dish_status", []):
        conn.execute("UPDATE dish_status SET status = ?, limit_qty = ?, reason = ?, updated_at = ?, updated_by = ? "
                     "WHERE dish_id = ? AND channel = ?",
                     (s["status"], s.get("limit_qty"), s.get("reason", ""), check_ts(s["updated_at"]),
                      s["updated_by"], s["dish_id"], s["channel"]))
        if "confirm_text" in s:  # 剧本里经执行工具完成的变更，补一条对应的审计记录
            insert(conn, "audit_log", [{"at": s["updated_at"], "preview_id": s["updated_by"].removeprefix("execute:"),
                                        "dish_id": s["dish_id"], "channel": s["channel"],
                                        "from_status": s.get("from_status", "on_sale"), "to_status": s["status"],
                                        "limit_qty": s.get("limit_qty"), "confirm_text": s["confirm_text"]}])
    conn.execute("UPDATE meta SET value = ? WHERE key = 'scene'", (name,))
    conn.commit()
    if str(path) == ":memory:":
        return conn
    final = Path(path)
    final.parent.mkdir(parents=True, exist_ok=True)
    tmp = _tmp_path(final)
    if tmp.exists():
        tmp.unlink()
    dest = sqlite3.connect(tmp)
    conn.backup(dest)
    dest.close()
    conn.close()
    os.replace(tmp, final)
    return sqlite3.connect(final)


def make_record(doc: dict, key: str, seed_dir: Path | None = None) -> dict:
    """切面自带的运行记录：在来源切面上按给定参数运行 plan.py --finalize，取其写出的运行记录。

    与店长在第一幕确认后写入的记录走同一条代码路径，保证第二、三幕读到的预测和要货与第一幕一致。
    """
    spec = doc["records"][key]
    with tempfile.TemporaryDirectory() as tmp:
        build_scene(spec["scene"], Path(tmp) / "resto.db", doc, records={}, seed_dir=seed_dir).close()
        args = [str(KIT_SCRIPTS / "plan.py"), "--finalize"]
        if spec.get("adjust"):
            args += ["--adjust", json.dumps(spec["adjust"], ensure_ascii=False)]
        try:
            out = subprocess.run([sys.executable, *args], cwd=tmp, env={**os.environ, "RESTO_HOME": tmp},
                                 capture_output=True, text=True, encoding="utf-8", timeout=120)
        except subprocess.TimeoutExpired:
            raise ValueError(f"生成运行记录 {key} 超时") from None
        if out.returncode != 0:
            raise ValueError(f"生成运行记录 {key} 失败：{out.stdout.strip() or out.stderr.strip()}")
        target = json.loads(out.stdout)["data"]["arrival_date"]
        return json.loads((Path(tmp) / "records" / f"plan_{target}.json").read_text(encoding="utf-8"))


RESET_PATTERNS = {"exports": ("*.csv", "*.html", "*.tmp"), "records": ("plan_*.json", "*.tmp")}


def switch_scene(name: str, home: Path | None = None, doc: dict | None = None,
                 seed_dir: Path | None = None) -> dict:
    """切换演示切面：原子替换 resto.db，删除 params.json，清空 exports/，records/ 换成切面自带的记录。"""
    home = Path(home) if home else runtime_dir()
    doc = doc or load_scenes()
    spec = resolve_scene(doc, name)
    records = {k: make_record(doc, k, seed_dir) for k in spec.get("records", [])}
    (home / "resto.db-journal").unlink(missing_ok=True)  # 旧库残留的回滚日志不能落到新库上
    build_scene(name, home / "resto.db", doc, records, seed_dir).close()
    for leftover in ("params.json", "params.json.tmp"):
        (home / leftover).unlink(missing_ok=True)
    for sub, patterns in RESET_PATTERNS.items():
        folder = home / sub
        folder.mkdir(parents=True, exist_ok=True)
        for pattern in patterns:
            for f in folder.glob(pattern):
                if f.is_file():
                    f.unlink()
    written = []
    for rec in records.values():
        f = home / "records" / f"plan_{rec['target_date']}.json"
        f.write_text(json.dumps(rec, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        written.append(f.name)
    return {"scene": name, "now": spec["now"], "records": written}


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m connector.db", description="SQLite 建库与装载")
    sub = parser.add_subparsers(dest="cmd", required=True)
    load = sub.add_parser("load", help="把一个种子的生成器输出装入运行时文件库")
    load.add_argument("--seed", type=int, required=True)
    load.add_argument("--db", help="库文件路径，缺省 $RESTO_HOME/resto.db")
    load.add_argument("--now", help="业务时点 YYYY-MM-DD HH:MM，缺省为评测期第一次要货决策的时点")
    scene = sub.add_parser("scene", help="切换演示切面（同时重置 params.json、exports/ 和 records/）")
    scene.add_argument("name", help="切面名，见 connector/scenes.json")
    args = parser.parse_args(argv)
    if args.cmd == "scene":
        try:
            info = switch_scene(args.name)
        except (ValueError, FileNotFoundError) as e:
            parser.error(str(e))
        records = "、".join(info["records"]) or "无"
        print(f"切面 {info['scene']} → resto.db（now {info['now']}；运行记录 {records}；params.json 已重置；exports/ 已清空）")
        return
    target = Path(args.db) if args.db else runtime_dir() / "resto.db"
    try:
        conn = build(SYNTHETIC / f"seed_{args.seed}", target, now=args.now)
    except (ValueError, FileNotFoundError) as e:
        parser.error(str(e))
    n_sales = conn.execute("SELECT COUNT(*) FROM sales").fetchone()[0]
    now = conn.execute("SELECT value FROM meta WHERE key = 'now'").fetchone()[0]
    conn.close()
    print(f"seed_{args.seed} → {target.name}（sales {n_sales} 行，now {now}）")


if __name__ == "__main__":
    main()
