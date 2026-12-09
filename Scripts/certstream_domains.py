import asyncio
import json
import websockets


async def main():
    async with websockets.connect("ws://localhost:8080/domains-only") as ws:
        with open("domains.jsonl", "a", encoding="utf-8") as f:
            async for msg in ws:
                data = json.loads(msg)
                if data.get("message_type") == "dns_entries":
                    f.write(json.dumps(data["data"]) + "\n")


asyncio.run(main())
