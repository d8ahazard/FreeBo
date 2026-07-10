"""Dev probe: connect to the app's /ws for N seconds and print the event types (and thought texts) the UI
would receive. Diagnoses 'the UI shows no thinking' without a browser."""
from __future__ import annotations

import asyncio
import json
import sys

import websockets  # type: ignore


async def main(seconds: float) -> None:
    counts: dict[str, int] = {}
    url = "ws://127.0.0.1:8200/ws"
    async with websockets.connect(url, max_size=2**24) as ws:
        loop = asyncio.get_event_loop()
        end = loop.time() + seconds
        while loop.time() < end:
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=max(0.1, end - loop.time()))
            except asyncio.TimeoutError:
                break
            try:
                e = json.loads(raw)
            except Exception:
                continue
            t = e.get("type", "?")
            counts[t] = counts.get(t, 0) + 1
            if t in ("thought", "status", "tool_call", "error"):
                txt = e.get("text") or e.get("status") or e.get("name") or e.get("error") or ""
                print(f"[{t}] {str(txt)[:120]}", flush=True)
    print("---- event counts ----", flush=True)
    for k, v in sorted(counts.items(), key=lambda kv: -kv[1]):
        print(f"{k}: {v}", flush=True)


if __name__ == "__main__":
    asyncio.run(main(float(sys.argv[1]) if len(sys.argv) > 1 else 30.0))
