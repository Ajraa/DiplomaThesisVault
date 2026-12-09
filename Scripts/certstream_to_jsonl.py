import asyncio
import websockets


async def main():
    async with websockets.connect("ws://localhost:8080/full-stream", max_size=None) as ws:
        with open("certstream.jsonl", "a", encoding="utf-8") as f:
            async for msg in ws:
                f.write(msg + "\n")


asyncio.run(main())
