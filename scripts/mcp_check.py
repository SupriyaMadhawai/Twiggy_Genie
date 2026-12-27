"""Drive the MCP server with the official MCP client, over real HTTP, like an external host.

  python scripts/mcp_check.py                              # local server
  python scripts/mcp_check.py https://your-app.example.com # deployed server
"""
import asyncio
import json
import sys

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000").rstrip("/")


async def main():
    token = httpx.post(BASE + "/api/eval/token", timeout=60, json={
        "diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 1000}).json()["token"]
    async with streamablehttp_client(BASE + "/mcp", headers={"Authorization": f"Bearer {token}"}) as (r, w, _):
        async with ClientSession(r, w) as session:
            await session.initialize()
            print("tools:", ", ".join(t.name for t in (await session.list_tools()).tools))

            async def call(name, args=None, expect_error=False):
                result = await session.call_tool(name, args or {})
                text = result.content[0].text
                assert result.isError == expect_error, f"{name}: {text}"
                print(("refused " if expect_error else "ok      ") + name)
                return None if expect_error else json.loads(text)

            found = await call("search_dishes", {"max_price": 300})
            await call("add_to_cart", {"dish_id": found["dishes"][0]["id"]})
            preview = await call("preview_order", {"max_total": 300})
            await call("place_order", {"confirmation_id": "made-up-id"}, expect_error=True)
            order = await call("place_order", {"confirmation_id": preview["confirmation_id"]})
            await call("place_order", {"confirmation_id": preview["confirmation_id"]}, expect_error=True)
            await call("track_order", {"order_id": order["order_id"]})
            await call("cancel_order", {"order_id": order["order_id"]})
    print("MCP check passed against", BASE)


asyncio.run(main())
