"""连接器测试（第一关）。M0 覆盖协议握手和工具清单；预览单规则与 as_of 在 M1、M4 补充。"""

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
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
