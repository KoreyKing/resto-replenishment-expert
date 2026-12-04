"""连接器测试（第一关）。M0 覆盖协议握手和工具清单；M1 覆盖建库装载与 as_of 可见性；预览单规则在 M4 补充。"""

import json
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

import datasource as ds
from connector import db

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "kit" / "resto-replenishment-expert" / "scripts"
SETTINGS = ROOT / ".claude" / "settings.json"
MCP_JSON = ROOT / ".mcp.json"
TOOL_NAMES = {
    "get_store_menu", "get_ingredient_stock", "get_promotions",
    "get_dish_status", "preview_dish_status", "execute_dish_status",
}


def rpc_session(lines: list[str]) -> list[dict]:
    """启动服务，按行写入消息，读回全部响应。"""
    out = subprocess.run(
        [sys.executable, "-m", "connector.server"],
        cwd=ROOT, input="\n".join(lines) + "\n", capture_output=True, text=True,
        encoding="utf-8", timeout=30, check=True,
    ).stdout
    return [json.loads(line) for line in out.splitlines() if line.strip()]


def req(msg_id, method, params=None) -> str:
    msg = {"jsonrpc": "2.0", "id": msg_id, "method": method}
    if params is not None:
        msg["params"] = params
    return json.dumps(msg, ensure_ascii=False)


def test_handshake_list_call_and_errors():
    replies = rpc_session([
        req(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                              "clientInfo": {"name": "test", "version": "0"}}),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
        req(2, "tools/list"),
        req(3, "tools/call", {"name": "get_store_menu", "arguments": {}}),
        req(4, "tools/call", {"name": "no_such_tool", "arguments": {}}),
        req(5, "ping"),
        req(6, "no/such/method"),
        "{not json",
    ])
    by_id = {r.get("id"): r for r in replies}
    assert len(replies) == 7, "通知不应有响应，其余 7 条各有一条响应"

    init = by_id[1]["result"]
    assert init["protocolVersion"] == "2025-06-18"
    assert init["serverInfo"]["name"] == "resto"
    assert "tools" in init["capabilities"]

    tools = by_id[2]["result"]["tools"]
    assert {t["name"] for t in tools} == TOOL_NAMES
    assert all(t["inputSchema"]["type"] == "object" for t in tools)

    ok = by_id[3]["result"]
    assert ok["isError"] is False and json.loads(ok["content"][0]["text"])["ok"] is True

    bad = by_id[4]["result"]
    assert bad["isError"] is True
    assert json.loads(bad["content"][0]["text"])["error"]["code"] == "NOT_FOUND"

    assert by_id[5]["result"] == {}
    assert by_id[6]["error"]["code"] == -32601
    assert by_id[None]["error"]["code"] == -32700


def test_unknown_protocol_version_falls_back_to_supported():
    reply = rpc_session([req(1, "initialize", {"protocolVersion": "1999-01-01"})])[0]
    assert reply["result"]["protocolVersion"] != "1999-01-01"


def test_permission_rules_name_existing_tools():
    """宿主权限规则里的 MCP 工具名必须是连接器实际提供的工具。"""
    perms = json.loads(SETTINGS.read_text(encoding="utf-8"))["permissions"]
    rules = [r for key in ("allow", "ask") for r in perms.get(key, []) if r.startswith("mcp__")]
    assert rules
    for r in rules:
        server, _, tool = r.removeprefix("mcp__").partition("__")
        assert server == "resto" and tool in TOOL_NAMES, f"权限规则指向不存在的工具：{r}"


def test_mcp_json_launches_resto_server():
    servers = json.loads(MCP_JSON.read_text(encoding="utf-8"))["mcpServers"]
    assert set(servers) == {"resto"}
    assert servers["resto"]["args"][-2:] == ["-m", "connector.server"]


# ---------- 建库与 as_of 可见性（《方案设计》4.1、4.2） ----------

NOW = "2026-11-20 12:00"


def sale(d: str, seg: str) -> dict:
    return {"date": d, "segment": seg, "dish_id": "D01", "channel": "dine_in", "sold": 5, "lost": 0, "cancelled": 0}


def lot(lot_id: str, eta: str | None, received_at: str | None, state: str) -> dict:
    return {"lot_id": lot_id, "ingredient_id": "I01", "qty": 2000, "expiry_date": "2026-11-22",
            "state": state, "eta": eta, "received_at": received_at, "remark": ""}


SMALL = {
    "sales": [sale("2026-11-18", "lunch"), sale("2026-11-18", "dinner"), sale("2026-11-19", "lunch")],
    "promotions": [
        {"promo_id": "P1", "type": "full_reduction", "channel": "delivery_a", "start_date": "2026-11-19",
         "end_date": "2026-11-19", "dish_ids": "D01", "published_at": "2026-11-16 10:00"},
        {"promo_id": "P2", "type": "dish_discount", "channel": "delivery_a", "start_date": "2026-11-22",
         "end_date": "2026-11-22", "dish_ids": "D01;D03", "published_at": "2026-11-19 10:00"},
    ],
    "calendar": [
        {"date": "2026-11-18", "rain_forecast": 0, "rain_actual": 1},
        {"date": "2026-11-19", "rain_forecast": 1, "rain_actual": 0},
        {"date": "2026-11-20", "rain_forecast": 1, "rain_actual": 1},
    ],
    "waste": [{"date": "2026-11-19", "ingredient_id": "I01", "lot_id": "A", "qty": 300}],
    "lots": [
        lot("A", "2026-11-18 08:00", "2026-11-18 08:00", "on_hand"),
        lot("B", "2026-11-19 08:00", "2026-11-19 14:30", "on_hand"),  # 原定 08:00，延至 14:30 到货
        lot("C", "2026-11-21 08:00", None, "in_transit"),
    ],
}


@pytest.fixture()
def small():
    return db.build_small(SMALL, {"store_name": "测试店", "now": NOW, "scene": "test"})


def test_as_of_defaults_to_now_and_rejects_future_or_bad_format(small):
    assert ds.DataSource(small).as_of == NOW
    assert ds.DataSource(small, "2026-11-19T09:45").as_of == "2026-11-19 09:45"
    with pytest.raises(ds.DataError) as e:
        ds.DataSource(small, "2026-11-20 12:01")
    assert e.value.code == "AS_OF_IN_FUTURE"
    for bad in ["2026/11/19 09:45", "2026-11-19", "2026-11-19 25:00", ""]:
        with pytest.raises(ds.DataError) as e:
            ds.DataSource(small, bad)
        assert e.value.code == "BAD_ARGS"


def test_sales_visible_only_after_segment_end(small):
    def seen(as_of):
        return {(r["date"], r["segment"]) for r in ds.DataSource(small, as_of).sales()}
    assert seen("2026-11-18 13:59") == set()
    assert seen("2026-11-18 14:00") == {("2026-11-18", "lunch")}
    assert seen("2026-11-18 20:59") == {("2026-11-18", "lunch")}
    assert seen("2026-11-18 21:00") == {("2026-11-18", "lunch"), ("2026-11-18", "dinner")}
    assert ("2026-11-19", "lunch") not in seen("2026-11-19 09:45")
    rows = ds.DataSource(small).sales(from_date="2026-11-19", to_date="2026-11-19")
    assert [(r["date"], r["segment"], r["sold"]) for r in rows] == [("2026-11-19", "lunch", 5)]


def test_promotions_visible_after_publication(small):
    assert [p["promo_id"] for p in ds.DataSource(small, "2026-11-16 09:59").promotions()] == []
    assert [p["promo_id"] for p in ds.DataSource(small, "2026-11-19 09:59").promotions()] == ["P1"]
    promos = ds.DataSource(small, "2026-11-19 10:00").promotions()
    assert [(p["promo_id"], p["dish_ids"]) for p in promos] == [("P1", ["D01"]), ("P2", ["D01", "D03"])]


def test_calendar_gives_actuals_for_past_days_and_published_forecasts_only(small):
    def cal(as_of):
        return {c["date"]: (c["rain_forecast"], c["rain_actual"]) for c in ds.DataSource(small, as_of).calendar()}
    # 11-19 09:45：前一天给实况（连同已发布的预报）；当天只给预报；11-20 的预报 11-19 18:00 才发布
    assert cal("2026-11-19 09:45") == {"2026-11-18": (0, 1), "2026-11-19": (1, None)}
    assert cal("2026-11-19 17:59") == {"2026-11-18": (0, 1), "2026-11-19": (1, None)}
    assert cal("2026-11-19 18:00") == {"2026-11-18": (0, 1), "2026-11-19": (1, None), "2026-11-20": (1, None)}
    assert cal("2026-11-20 00:00")["2026-11-19"] == (1, 0)
    assert cal("2026-11-17 18:00") == {"2026-11-18": (0, None)}


def test_waste_visible_after_close(small):
    assert ds.DataSource(small, "2026-11-19 20:59").waste() == []
    assert [w["qty"] for w in ds.DataSource(small, "2026-11-19 21:00").waste()] == [300]


def lots_at(now: str) -> dict:
    """lots 是 now 时点的快照：每个时点单独建库（与演示切面按时点各存一份库的做法一致）。"""
    conn = db.build_small({"lots": SMALL["lots"]}, {"store_name": "测试店", "now": now, "scene": "test"})
    return {x["lot_id"]: x for x in ds.DataSource(conn).lots()}


def test_lots_in_transit_and_overdue_at_now():
    def view(now):
        return {k: (x["state"], x["overdue"]) for k, x in lots_at(now).items()}
    assert view("2026-11-19 07:59") == {"A": ("on_hand", False), "B": ("in_transit", False), "C": ("in_transit", False)}
    assert view("2026-11-19 08:00")["B"] == ("in_transit", False), "eta 恰等于 now 不算逾期"
    assert view("2026-11-19 09:45")["B"] == ("in_transit", True), "原定 08:00 未到，逾期"
    assert lots_at("2026-11-19 09:45")["B"]["received_at"] is None, "实际到货时刻是未来信息，在途时不暴露"
    assert view("2026-11-19 14:30")["B"] == ("on_hand", False), "延误批次到货后在库"
    assert view("2026-11-18 07:00")["A"] == ("in_transit", False), "received_at 晚于 now 视为在途"
    assert view("2026-11-21 08:01")["C"] == ("in_transit", True)


def test_snapshots_only_readable_at_now(small):
    """lots 没有下单时刻、dish_status 没有历史：as_of 早于 now 时读取会看到未来状态，直接拒绝。"""
    assert [x["lot_id"] for x in ds.DataSource(small).lots(ingredient_id="I02")] == []
    assert ds.DataSource(small).dish_status() == []
    for read in ("lots", "dish_status"):
        with pytest.raises(ds.DataError) as e:
            getattr(ds.DataSource(small, "2026-11-19 09:45"), read)()
        assert e.value.code == "AS_OF_NOT_NOW"
    assert ds.DataSource(small, "2026-11-19 09:45").meta()["as_of"] == "2026-11-19 09:45"


def test_bad_date_args_and_bad_stored_times(small):
    for bad in ["garbage", "2026-11-9"]:
        with pytest.raises(ds.DataError) as e:
            ds.DataSource(small).sales(from_date=bad)
        assert e.value.code == "BAD_ARGS"
    with pytest.raises(ds.DataError) as e:
        ds.DataSource(small).calendar(to_date="2026/11/20")
    assert e.value.code == "BAD_ARGS"
    small.execute("UPDATE meta SET value = '2026-11-20 12:00:00' WHERE key = 'now'")
    with pytest.raises(ds.DataError) as e:
        ds.DataSource(small)
    assert e.value.code == "DATA_INVALID", "库内数据不合规不应归咎于调用方参数"


def test_db_rejects_non_canonical_times():
    """字符串比较即时间先后的前提：业务日期和时刻在写库时就被约束为规范格式。"""
    promo = dict(SMALL["promotions"][0])
    bad_rows = [
        ("promotions", {**promo, "published_at": "2026-11-16"}),
        ("promotions", {**promo, "published_at": "2026-11-16T10:00"}),
        ("waste", {"date": "2026-11-19 00:00", "ingredient_id": "I01", "lot_id": "A", "qty": 1}),
        ("sales", {**sale("2026-11-18", "lunch"), "date": "2026-11-9"}),
        ("lots", lot("X", "2026-11-19 08:00:00", None, "in_transit")),
    ]
    for table, row in bad_rows:
        with pytest.raises(sqlite3.IntegrityError):
            db.build_small({table: [row]}, {"now": NOW})
    with pytest.raises(ValueError):
        db.build_small({}, {"now": "2026-11-20 12:00:00"})


def test_readonly_connection_and_runtime_home(tmp_path, monkeypatch):
    path = tmp_path / "resto.db"
    db.build_small(SMALL, {"store_name": "测试店", "now": NOW, "scene": "test"}, path=path).close()
    monkeypatch.setenv("RESTO_HOME", str(tmp_path))
    conn = ds.connect()
    assert ds.DataSource(conn).as_of == NOW
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("UPDATE meta SET value = 'x' WHERE key = 'now'")
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute(f"ATTACH DATABASE '{path}' AS w")
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("UPDATE w.meta SET value = 'x' WHERE key = 'scene'")
    conn.set_authorizer(None)  # 去掉授权器，单独验证 mode=ro 这一层
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        conn.execute("UPDATE meta SET value = 'x' WHERE key = 'now'")
    assert dict(sqlite3.connect(path).execute("SELECT key, value FROM meta").fetchall())["scene"] == "test"
    with pytest.raises(ds.DataError) as e:
        ds.connect(tmp_path / "missing.db")
    assert e.value.code == "DB_NOT_FOUND"


def test_seed_db_loads_master_data_and_hides_eval_period(tmp_path):
    from data.generator import generate

    seed_dir = generate(42, tmp_path / "seed_42")
    conn = db.build(seed_dir)
    count = lambda t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]  # noqa: E731
    assert (count("dishes"), count("recipes"), count("ingredients"), count("sales")) == (8, 18, 10, 42 * 48)
    assert count("lots") == 10 and count("waste") == 0
    meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
    assert meta == {"store_name": "栗米小厨", "now": "2026-11-08 21:30", "scene": "seed_42"}
    status = conn.execute("SELECT channel, status, COUNT(*) FROM dish_status GROUP BY 1, 2").fetchall()
    assert sorted(status) == [("delivery_a", "on_sale", 8), ("delivery_b", "on_sale", 8), ("dine_in", "on_sale", 8)]
    margins = conn.execute("SELECT margin_dine_in, margin_delivery_a, margin_delivery_b FROM dishes").fetchall()
    assert all(a == b == round(m * 0.7, 2) for m, a, b in margins)
    source = ds.DataSource(conn)
    assert max(r["date"] for r in source.sales()) == "2026-11-08", "评测期销量不可见"
    assert all(p["published_at"] <= "2026-11-08 21:30" for p in source.promotions())
    assert max(c["date"] for c in source.calendar()) == "2026-11-09"


def test_time_constants_match_generator_config():
    cfg = json.loads((ROOT / "data" / "generator" / "config.json").read_text(encoding="utf-8"))["store"]
    assert ds.SEGMENTS == {k: tuple(v) for k, v in cfg["segments"].items()}
    assert (ds.CLOSE_TIME, ds.FORECAST_PUBLISH_TIME) == (cfg["close_time"], cfg["forecast_publish_time"])


def test_kit_scripts_run_on_python39(tmp_path):
    """宿主中的 python3 可能是系统自带的 3.9：套件脚本须带 future 导入，并能在 3.9 上实跑。"""
    for py in SCRIPTS.glob("*.py"):
        assert "from __future__ import annotations" in py.read_text(encoding="utf-8"), f"{py.name} 缺 future 导入"
    py39 = shutil.which("python3", path="/usr/bin")
    if not py39:
        pytest.skip("本机没有 /usr/bin/python3")
    version = subprocess.run([py39, "-c", "import sys; print(sys.version_info[:2] == (3, 9))"],
                             capture_output=True, text=True, check=True).stdout.strip()
    if version != "True":
        pytest.skip("/usr/bin/python3 不是 3.9")
    db.build_small(SMALL, {"store_name": "测试店", "now": "2026-11-19 09:45", "scene": "test"},
                   path=tmp_path / "resto.db").close()
    code = ("import json, datasource as ds; s = ds.DataSource(ds.connect()); "
            "print(json.dumps([len(s.sales()), [x['overdue'] for x in s.lots()], len(s.calendar())]))")
    out = subprocess.run([py39, "-I", "-c", f"import sys; sys.path.insert(0, {str(SCRIPTS)!r}); {code}"],
                         cwd=tmp_path, env={"RESTO_HOME": str(tmp_path)}, capture_output=True, text=True,
                         timeout=60)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == [2, [False, True, False], 2]
