#!/usr/bin/env python3
"""Print the daily digest text from splitpro-mcp, or nothing if no new expenses.

Run it from cron (or an agent's scheduler) and forward stdout to a chat.
No language model is involved: the server builds the message.

    SPLITPRO_MCP_URL=https://splitpro-mcp.example.lan/mcp SPLITPRO_MCP_TOKEN=... ./digest.py --hours 24
"""
import argparse
import json
import os
import sys
import urllib.request


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=int, default=24)
    ap.add_argument("--group", default=None)
    args = ap.parse_args()

    arguments = {"hours": args.hours}
    if args.group:
        arguments["group"] = args.group
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": "new_expenses_digest", "arguments": arguments}}).encode()
    req = urllib.request.Request(
        os.environ["SPLITPRO_MCP_URL"], data=body, method="POST",
        headers={"Authorization": f"Bearer {os.environ['SPLITPRO_MCP_TOKEN']}",
                 "Content-Type": "application/json",
                 "Accept": "application/json, text/event-stream",
                 "MCP-Protocol-Version": "2025-06-18"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        result = json.load(resp)["result"]
    if result.get("isError"):
        print(result["content"][0]["text"], file=sys.stderr)
        return 1
    data = result.get("structuredContent") or json.loads(result["content"][0]["text"])
    if data.get("text"):
        print(data["text"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
