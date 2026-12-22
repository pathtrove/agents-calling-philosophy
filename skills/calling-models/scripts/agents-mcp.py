#!/usr/bin/env python3
"""Expose the live CPA + harness entry query as a read-only MCP tool."""

import json
from pathlib import Path
import subprocess
import sys


TOOL = {
    "name": "agents_ask",
    "description": "实时查询 CPA 8317 (/tools-status/models) 与宿主 harness (/tools-status/harnesses) 最新状态、用途路由、下线提醒与调用入口。可选 host 指定目标机器（默认自动识别当前机器）。",
    "inputSchema": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "minLength": 1},
            "host": {"type": "string", "minLength": 1},
        },
        "required": ["name"],
        "additionalProperties": False,
    },
    "annotations": {"readOnlyHint": True, "idempotentHint": True, "openWorldHint": True},
}

PROTOCOL_VERSIONS = {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}


def call_tool(params):
    arguments = params.get("arguments", {})
    allowed = {"name", "host"}
    if (
        params.get("name") != TOOL["name"]
        or not isinstance(arguments, dict)
        or "name" not in arguments
        or not set(arguments).issubset(allowed)
        or not isinstance(arguments["name"], str)
        or ("host" in arguments and not isinstance(arguments["host"], str))
    ):
        return {"error": {"code": -32602, "message": "agents_ask 需要字符串参数 name，可选字符串参数 host。"}}
    name = arguments["name"]
    host = arguments.get("host")
    if not name.strip() or "\0" in name:
        return {"result": {
            "content": [{"type": "text", "text": "请填写有效的登记名、别名或用途。"}],
            "isError": True,
        }}
    if host is not None and (not host.strip() or "\0" in host):
        return {"result": {
            "content": [{"type": "text", "text": "host 参数不能为空。"}],
            "isError": True,
        }}

    cli = Path(__file__).with_name("agents-query.py")
    cmd = [sys.executable, str(cli), "ask"]
    if host is not None:
        cmd.extend(["--host", host.strip()])
    cmd.extend(["--", name])
    try:
        query = subprocess.run(
            cmd,
            capture_output=True, text=True, encoding="utf-8", timeout=25,
        )
        output = (query.stdout if query.returncode == 0 else query.stderr).strip()
        result = {"content": [{"type": "text", "text": output or "查询入口失败。"}]}
        if query.returncode:
            result["isError"] = True
    except (OSError, subprocess.TimeoutExpired):
        result = {"content": [{"type": "text", "text": "调用入口查询程序失败。"}],
                  "isError": True}
    return {"result": result}


def dispatch(method, params):
    if method == "initialize":
        version = params.get("protocolVersion")
        if not isinstance(version, str) or version not in PROTOCOL_VERSIONS:
            version = "2025-11-25"
        return {"result": {
            "protocolVersion": version,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "agents", "version": "0.3.1"},
        }}
    if method == "tools/list":
        return {"result": {"tools": [TOOL]}}
    if method == "tools/call":
        return call_tool(params)
    if method == "ping":
        return {"result": {}}
    return {"error": {"code": -32601, "message": "Method not found"}}


def serve():
    for line in sys.stdin:
        try:
            request = json.loads(line)
        except ValueError:
            print(json.dumps({"jsonrpc": "2.0", "id": None,
                              "error": {"code": -32700, "message": "Parse error"}}), flush=True)
            continue
        if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
            print(json.dumps({"jsonrpc": "2.0", "id": None,
                              "error": {"code": -32600, "message": "Invalid request"}}), flush=True)
            continue
        if "id" not in request:
            continue
        params = request.get("params", {})
        if not isinstance(params, dict):
            response = {"error": {"code": -32602, "message": "Invalid params"}}
        else:
            response = dispatch(request.get("method"), params)
        print(json.dumps({"jsonrpc": "2.0", "id": request["id"], **response}), flush=True)


if __name__ == "__main__":
    serve()
