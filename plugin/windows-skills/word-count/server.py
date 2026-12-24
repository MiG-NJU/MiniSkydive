"""A text-only stdio MCP server. Copy this folder to start a skill."""
import re
import json
import sys


def serve(name, description, field, run):
    for raw in sys.stdin.buffer:
        message = json.loads(raw)
        if "id" not in message:
            continue
        reply = {"jsonrpc": "2.0", "id": message["id"]}
        method = message["method"]
        if method == "initialize":
            reply["result"] = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                               "serverInfo": {"name": name, "version": "1.0"}}
        elif method == "tools/list":
            schema = {"type": "object", "properties": {field: {"type": "string"}}, "required": [field]}
            reply["result"] = {"tools": [{"name": name, "description": description, "inputSchema": schema}]}
        elif method == "tools/call" and message["params"]["name"] == name:
            try:
                value = run(message["params"]["arguments"][field])
                reply["result"] = {"content": [{"type": "text", "text": value if isinstance(value, str)
                                                else json.dumps(value, ensure_ascii=False)}]}
                if isinstance(value, dict):
                    reply["result"]["structuredContent"] = value
            except Exception:
                reply["result"] = {"isError": True, "content": [{"type": "text", "text": "Tool failed"}]}
        elif method == "ping":
            reply["result"] = {}
        else:
            reply["error"] = {"code": -32601, "message": "Unknown method"}
        print(json.dumps(reply), flush=True)


def count(text):
    chinese = len(re.findall(r"[\u3400-\u9fff]", text))
    words = len(re.findall(r"[a-zA-Z]+(?:['-][a-zA-Z]+)*", text))
    return f"汉字 {chinese} 个，英文 {words} 词，共 {len(text)} 个字符。"


if __name__ == "__main__":
    serve("count", "Count Chinese characters and English words", "text", count)
