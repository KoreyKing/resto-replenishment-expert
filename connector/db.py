"""SQLite 建表与装载（《方案设计》4.1）。只用标准库。

- build()：把一个种子的生成器输出装入 SQLite；演示用文件库，回测用内存库。
- build_small()：单元测试的小数据建库入口，只写入给定的表和 meta。
- 命令行：uv run python -m connector.db load --seed 42，写入 $RESTO_HOME/resto.db（缺省 data/runtime/）。

场景切换与演示切面在 M4 实现。日期存 YYYY-MM-DD，业务时刻存 YYYY-MM-DD HH:MM，由 CHECK 约束保证，
所以字符串比较即时间先后（datasource 依赖这一点）。预览单的有效期按真实时钟计，不受此约束。
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "data" / "generator" / "config.json"
SYNTHETIC = ROOT / "data" / "synthetic"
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


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m connector.db", description="SQLite 建库与装载")
    sub = parser.add_subparsers(dest="cmd", required=True)
    load = sub.add_parser("load", help="把一个种子的生成器输出装入运行时文件库")
    load.add_argument("--seed", type=int, required=True)
    load.add_argument("--db", help="库文件路径，缺省 $RESTO_HOME/resto.db")
    load.add_argument("--now", help="业务时点 YYYY-MM-DD HH:MM，缺省为评测期第一次要货决策的时点")
    args = parser.parse_args(argv)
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
