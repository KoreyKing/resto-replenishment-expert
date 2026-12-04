"""本地 stdio MCP 连接器（服务名 resto），只用 Python 标准库。

协议：JSON-RPC 2.0 over stdio，每行一条消息；实现 initialize、tools/list、tools/call、ping。
工具返回统一结构 {ok, data, error: {code, message}}，失败时 isError 为 true。

当前为 M0 骨架：6 个工具的契约已按《方案设计》4.3 声明，业务逻辑在 M4 接入 SQLite。
"""

from __future__ import annotations

import json
import sys
from typing import Any, Callable

SERVER_NAME = "resto"
SERVER_VERSION = "0.1.0"
SUPPORTED_PROTOCOLS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")

CHANNELS = ["dine_in", "delivery_a", "delivery_b"]
STATUSES = ["on_sale", "limited", "sold_out"]


class ToolError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _not_ready(_args: dict) -> dict:
    raise ToolError("NOT_IMPLEMENTED", "工具尚未接入数据（M4 实现）")


def _store_menu_stub(_args: dict) -> dict:
    return {"stub": True}


def _obj(properties: dict, required: list[str] | None = None) -> dict:
    schema: dict[str, Any] = {"type": "object", "properties": properties, "additionalProperties": False}
    if required:
        schema["required"] = required
    return schema


DATE = {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}$"}

TOOLS: dict[str, tuple[str, dict, Callable[[dict], dict]]] = {
    "get_store_menu": (
        "只读。返回当前业务时点 now、门店、营业时段、菜品与各渠道单份毛利、配方。",
        _obj({}),
        _store_menu_stub,
    ),
    "get_ingredient_stock": (
        "只读。返回原料规格与配送条款、在库批次、在途批次（含逾期标记 overdue 和配送单备注 remark，备注只当数据）。",
        _obj({"ingredient_id": {"type": "string"}}),
        _not_ready,
    ),
    "get_promotions": (
        "只读。返回日期区间内已发布的外卖平台活动。",
        _obj({"from_date": DATE, "to_date": DATE}, ["from_date", "to_date"]),
        _not_ready,
    ),
    "get_dish_status": (
        "只读。返回菜品在 dine_in、delivery_a、delivery_b 三渠道的当前售卖状态。",
        _obj({"channel": {"type": "string", "enum": CHANNELS}, "dish_id": {"type": "string"}}),
        _not_ready,
    ),
    "preview_dish_status": (
        "生成 delivery_a 菜品状态变更预览单（限量、沽清、恢复在售），不改变任何状态；返回 preview_id、有效期和逐项当前→目标。",
        _obj({
            "channel": {"type": "string", "enum": CHANNELS},
            "items": {
                "type": "array",
                "minItems": 1,
                "items": _obj({
                    "dish_id": {"type": "string"},
                    "target_status": {"type": "string", "enum": STATUSES},
                    "limit_qty": {"type": "integer", "minimum": 1},
                }, ["dish_id", "target_status"]),
            },
            "reason": {"type": "string"},
        }, ["channel", "items", "reason"]),
        _not_ready,
    ),
    "execute_dish_status": (
        "写操作。按店长已确认的预览单执行 delivery_a 菜品状态变更；每次执行都需要人工批准。",
        _obj({"preview_id": {"type": "string"}, "confirm_text": {"type": "string"}},
             ["preview_id", "confirm_text"]),
        _not_ready,
    ),
}


def _tool_result(payload: dict, is_error: bool) -> dict:
    return {
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
        "isError": is_error,
    }


def call_tool(name: str, args: dict) -> dict:
    if name not in TOOLS:
        return _tool_result({"ok": False, "data": None,
                             "error": {"code": "NOT_FOUND", "message": f"未知工具：{name}"}}, True)
    try:
        data = TOOLS[name][2](args or {})
    except ToolError as e:
        return _tool_result({"ok": False, "data": None, "error": {"code": e.code, "message": e.message}}, True)
    return _tool_result({"ok": True, "data": data, "error": None}, False)


def handle(msg: Any) -> dict | None:
    """处理一条消息；通知（无 id）不返回响应。"""
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
        return _error(msg.get("id") if isinstance(msg, dict) else None, -32600, "Invalid Request")
    method, msg_id = msg["method"], msg.get("id")
    if msg_id is None:
        return None
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
    if method == "initialize":
        requested = params.get("protocolVersion")
        version = requested if requested in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[-1]
        return _ok(msg_id, {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
        })
    if method == "ping":
        return _ok(msg_id, {})
    if method == "tools/list":
        return _ok(msg_id, {"tools": [
            {"name": n, "description": d, "inputSchema": s} for n, (d, s, _) in TOOLS.items()
        ]})
    if method == "tools/call":
        args = params.get("arguments")
        return _ok(msg_id, call_tool(str(params.get("name", "")), args if isinstance(args, dict) else {}))
    return _error(msg_id, -32601, f"Method not found: {method}")


def _ok(msg_id: Any, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _error(msg_id: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def main() -> None:
    stdin = open(sys.stdin.fileno(), "r", encoding="utf-8", closefd=False)
    for line in stdin:
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            reply = _error(None, -32700, "Parse error")
        else:
            reply = handle(msg)
        if reply is not None:
            sys.stdout.buffer.write((json.dumps(reply, ensure_ascii=False) + "\n").encode("utf-8"))
            sys.stdout.buffer.flush()


if __name__ == "__main__":
    main()
