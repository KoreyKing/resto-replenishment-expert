"""只读数据模块：按 as_of 截断可见信息（《方案设计》4.2）。计算脚本的命令行入口和回测共用。

兼容 Python 3.9+，只用标准库。可见性规则：
- as_of 缺省取 meta.now；晚于 meta.now 报 AS_OF_IN_FUTURE。格式 YYYY-MM-DD HH:MM。
- sales：该时段结束后可见（午市 14:00、晚市 21:00）。
- promotions：published_at 不晚于 as_of 时可见。
- waste：当日收市（21:00）后可见。
- calendar：早于 as_of 当天的日期给实况（连同已发布的预报）；其余日期只在预报发布时点
  （前一日 18:00）不晚于 as_of 时给预报，实况为 None；尚未发布的日期不返回。
- lots：received_at 不晚于 as_of 为在库，否则为在途（不返回 received_at）；在途且 eta 早于 as_of 为逾期（overdue）。
- lots、dish_status 是 meta.now 时点的快照（没有下单时刻和历史数量），只在 as_of 等于 now 时可读，
  否则报 AS_OF_NOT_NOW；回测自行仿真库存与菜品状态。

库内业务时刻由建库时的 CHECK 约束保证为 YYYY-MM-DD HH:MM，字符串比较即时间先后。
错误码：DB_NOT_FOUND、DB_NOT_READY、DATA_INVALID（库内数据不合规）、BAD_ARGS（参数无效）、
AS_OF_IN_FUTURE、AS_OF_NOT_NOW。
"""

from __future__ import annotations

import os
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

SEGMENTS = {"lunch": ("10:00", "14:00"), "dinner": ("17:00", "21:00")}
CLOSE_TIME = "21:00"
FORECAST_PUBLISH_TIME = "18:00"  # 前一日
TS_FORMAT = "%Y-%m-%d %H:%M"

Row = Dict[str, Any]


class DataError(Exception):
    """数据不可用或参数无效；计算脚本映射为退出码 3。"""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def default_db_path() -> Path:
    home = os.environ.get("RESTO_HOME")
    return (Path(home) if home else Path.cwd() / "data" / "runtime") / "resto.db"


_READ_ACTIONS = {getattr(sqlite3, n) for n in ("SQLITE_SELECT", "SQLITE_READ", "SQLITE_FUNCTION", "SQLITE_RECURSIVE")
                 if hasattr(sqlite3, n)}


def _read_only(action: int, *_: Any) -> int:
    return sqlite3.SQLITE_OK if action in _READ_ACTIONS else sqlite3.SQLITE_DENY


def connect(path: Optional[Path] = None) -> sqlite3.Connection:
    """以只读模式（mode=ro）打开运行时库，并用授权器只放行读操作（挡住 ATTACH 等绕过方式）。"""
    db = Path(path) if path else default_db_path()
    if not db.is_file():
        raise DataError("DB_NOT_FOUND", f"找不到数据库 {db.name}（按环境变量 RESTO_HOME，缺省为当前目录下的 "
                                        "data/runtime/ 查找），请先装载数据")
    conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    conn.set_authorizer(_read_only)
    return conn


def normalize_ts(value: str) -> str:
    """参数时点：接受 YYYY-MM-DD HH:MM（或以 T 分隔），返回规范形式；否则报 BAD_ARGS。"""
    try:
        return datetime.strptime(str(value).replace("T", " ", 1), TS_FORMAT).strftime(TS_FORMAT)
    except ValueError:
        raise DataError("BAD_ARGS", f"时点格式应为 YYYY-MM-DD HH:MM：{value!r}") from None


def _date_arg(value: Optional[str], default: str) -> str:
    if value is None:
        return default
    try:
        if datetime.strptime(str(value), "%Y-%m-%d").strftime("%Y-%m-%d") == str(value):
            return str(value)
    except ValueError:
        pass
    raise DataError("BAD_ARGS", f"日期格式应为 YYYY-MM-DD：{value!r}")


def _data_ts(value: str, what: str) -> str:
    """库内时刻：必须已是规范形式，否则报 DATA_INVALID（问题在数据，不在调用方参数）。"""
    try:
        if datetime.strptime(str(value), TS_FORMAT).strftime(TS_FORMAT) == value:
            return value
    except ValueError:
        pass
    raise DataError("DATA_INVALID", f"{what} 的时刻格式不合规：{value!r}")


def _prev_day(d: str) -> str:
    return (datetime.strptime(d, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")


class DataSource:
    """按 as_of 只读取数。conn 可以是 connect() 的只读连接，也可以是回测的内存库连接。"""

    def __init__(self, conn: sqlite3.Connection, as_of: Optional[str] = None):
        self.conn = conn
        try:
            meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
        except sqlite3.DatabaseError as e:
            raise DataError("DB_NOT_READY", f"数据库未初始化：{e}") from None
        if "now" not in meta:
            raise DataError("DB_NOT_READY", "meta 缺少 now")
        self._meta = meta
        self.now = _data_ts(meta["now"], "meta.now")
        self.as_of = self.now if as_of is None else normalize_ts(as_of)
        if self.as_of > self.now:
            raise DataError("AS_OF_IN_FUTURE", f"as_of {self.as_of} 晚于当前时点 {self.now}")

    # ---------- 通用 ----------

    def _rows(self, sql: str, params: tuple = ()) -> List[Row]:
        cur = self.conn.execute(sql, params)
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]

    @property
    def as_of_date(self) -> str:
        return self.as_of[:10]

    # ---------- 主数据与当前状态（不随 as_of 变化） ----------

    def _require_now(self, what: str) -> None:
        if self.as_of != self.now:
            raise DataError("AS_OF_NOT_NOW", f"{what} 是 {self.now} 时点的快照，as_of {self.as_of} 不能读取")

    def meta(self) -> Row:
        return {**self._meta, "as_of": self.as_of}

    def dishes(self) -> List[Row]:
        return self._rows("SELECT * FROM dishes ORDER BY dish_id")

    def recipes(self) -> List[Row]:
        return self._rows("SELECT * FROM recipes ORDER BY dish_id, ingredient_id")

    def ingredients(self) -> List[Row]:
        return self._rows("SELECT * FROM ingredients ORDER BY ingredient_id")

    def dish_status(self) -> List[Row]:
        self._require_now("dish_status")
        return self._rows("SELECT * FROM dish_status ORDER BY dish_id, channel")

    # ---------- 按 as_of 截断 ----------

    def sales(self, from_date: Optional[str] = None, to_date: Optional[str] = None) -> List[Row]:
        ends = " ".join(f"WHEN '{seg}' THEN '{end}'" for seg, (_, end) in SEGMENTS.items())
        sql = (f"SELECT * FROM sales WHERE date || ' ' || CASE segment {ends} END <= ? "
               "AND date >= ? AND date <= ? ORDER BY date, segment DESC, dish_id, channel")
        return self._rows(sql, (self.as_of, _date_arg(from_date, "0000-00-00"), _date_arg(to_date, "9999-99-99")))

    def promotions(self) -> List[Row]:
        rows = self._rows("SELECT * FROM promotions WHERE published_at <= ? ORDER BY start_date, promo_id",
                          (self.as_of,))
        for r in rows:
            r["dish_ids"] = [d for d in r["dish_ids"].split(";") if d]
        return rows

    def waste(self) -> List[Row]:
        return self._rows("SELECT * FROM waste WHERE date || ' ' || ? <= ? ORDER BY date, ingredient_id, lot_id",
                          (CLOSE_TIME, self.as_of))

    def calendar(self, from_date: Optional[str] = None, to_date: Optional[str] = None) -> List[Row]:
        out = []
        for r in self._rows("SELECT * FROM calendar WHERE date >= ? AND date <= ? ORDER BY date",
                            (_date_arg(from_date, "0000-00-00"), _date_arg(to_date, "9999-99-99"))):
            published = f"{_prev_day(r['date'])} {FORECAST_PUBLISH_TIME}" <= self.as_of
            if r["date"] < self.as_of_date:
                out.append({"date": r["date"], "rain_forecast": r["rain_forecast"] if published else None,
                            "rain_actual": r["rain_actual"]})
            elif published:
                out.append({"date": r["date"], "rain_forecast": r["rain_forecast"], "rain_actual": None})
        return out

    def lots(self, ingredient_id: Optional[str] = None) -> List[Row]:
        self._require_now("lots")
        sql = "SELECT * FROM lots" + (" WHERE ingredient_id = ?" if ingredient_id else "") + \
              " ORDER BY ingredient_id, expiry_date, lot_id"
        out = []
        for r in self._rows(sql, (ingredient_id,) if ingredient_id else ()):
            if r["received_at"] is not None:
                _data_ts(r["received_at"], f"lots.{r['lot_id']}.received_at")
            if r["eta"]:
                _data_ts(r["eta"], f"lots.{r['lot_id']}.eta")
            out.append(visible_lot(r, self.as_of))
        return out


def visible_lot(row: Row, as_of: str) -> Row:
    """批次在 as_of 时点的可见形态（纯函数；DataSource.lots() 与回测共用，时刻须已是规范形式）。

    received_at 不晚于 as_of 为在库；否则为在途，并隐藏 received_at（到货时刻是未来信息）。
    无到货时刻的在库批次视为早已入库。在途且 eta 早于 as_of 为逾期（overdue）。返回新字典，不修改入参。
    """
    r = dict(row)
    received = r.get("received_at")
    arrived = received <= as_of if received is not None else r["state"] == "on_hand"
    eta = r.get("eta") or None
    r["state"] = "on_hand" if arrived else "in_transit"
    r["overdue"] = (not arrived) and eta is not None and eta < as_of
    if not arrived:
        r["received_at"] = None
    return r
