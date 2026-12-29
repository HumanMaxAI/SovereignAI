"""Attacker for test_l3_floods.py. Runs in a container on the edge's network.

usage: l3_flood_client.py KIND CONNECTIONS SECONDS [CREDENTIAL]
KIND  revoke    fake revokes to the main entry, one after another
      requests  requests without a credential, one every 4 s per connection
      squat     no credential: connect, wait 2.5 s, ask once, reconnect at once
      body      a valid credential, 9 KB of a declared 900 KB, then 1 byte per 3 s
      refused   the same with a bad credential, silent after the first 9 KB
      blast     the same, but sends as much of the 900 KB as is taken
      upload    GET of the public console with 9 KB of a declared 60 KB body
      unread    GET of the public file CREDENTIAL, never reading the answer
Every connection that is closed is replaced at once.
"""

import asyncio
import sys
import time

KIND, COUNT, SECONDS = sys.argv[1], int(sys.argv[2]), float(sys.argv[3])
CREDENTIAL = sys.argv[4] if len(sys.argv) > 4 else ""
END = time.monotonic() + SECONDS
stats = {"open": 0, "peak": 0, "connects": 0, "answers": {}}


def head(path, length, credential=""):
    auth = f"Authorization: Bearer {credential}\r\n" if credential else ""
    return (
        f"POST {path} HTTP/1.1\r\nHost: edge\r\n{auth}Content-Type: application/json\r\n"
        f"Accept: application/json, text/event-stream\r\nContent-Length: {length}\r\n\r\n"
    ).encode()


async def answer(reader):
    """Read one response; False when the server closes the connection."""
    raw = await reader.readuntil(b"\r\n\r\n")
    status = raw.split(b" ", 2)[1].decode()
    stats["answers"][status] = stats["answers"].get(status, 0) + 1
    fields = dict(
        line.split(b": ", 1) for line in raw.lower().split(b"\r\n")[1:] if b": " in line
    )
    await reader.readexactly(int(fields.get(b"content-length", b"0")))
    return fields.get(b"connection") != b"close"


async def attack(reader, writer):
    if KIND == "unread":
        writer.transport.pause_reading()
        writer.write(f"GET {CREDENTIAL} HTTP/1.1\r\nHost: edge\r\n\r\n".encode())
        await asyncio.sleep(12)
        return
    if KIND == "blast":
        writer.write(head("/mcp", 900_000, "fake") + b" " * 890_000)
        while await reader.read(4096) != b"":
            pass
        return
    if KIND in ("refused", "upload"):
        writer.write(
            head("/mcp", 900_000, "fake") + b" " * 9000
            if KIND == "refused"
            else b"GET /console/ HTTP/1.1\r\nHost: edge\r\nContent-Length: 60000\r\n\r\n" + b" " * 9000
        )
        await answer(reader)
        while await reader.read(1) != b"":
            pass
        return
    if KIND == "body":
        writer.write(head("/mcp", 900_000, CREDENTIAL) + b" " * 9000)
        reply = asyncio.ensure_future(answer(reader))
        try:
            while not reply.done():
                await asyncio.wait([reply], timeout=3)
                writer.write(b" ")
                await writer.drain()
            await reply
            # Keep sending after the refusal, as long as the server lets us.
            while await reader.read(1) != b"":
                pass
        finally:
            reply.cancel()
        return
    request = (
        head("/v1/revoke", 2, "fake") if KIND == "revoke" else head("/v1/policies", 2)
    ) + b"{}"
    while True:
        if KIND == "squat":
            await asyncio.sleep(2.5)
        writer.write(request)
        if not await answer(reader):
            return
        if KIND != "revoke":
            await asyncio.sleep(4)


async def client(n):
    await asyncio.sleep(n / COUNT * 2)
    while time.monotonic() < END:
        writer = None
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_connection("edge", 8000), 10)
            stats["connects"] += 1
            stats["open"] += 1
            stats["peak"] = max(stats["peak"], stats["open"])
            try:
                await attack(reader, writer)
            finally:
                stats["open"] -= 1
        except (OSError, EOFError, asyncio.TimeoutError):
            await asyncio.sleep(0.05)
        finally:
            if writer:
                writer.close()
        if KIND == "requests":
            await asyncio.sleep(4)


async def main():
    clients = [asyncio.ensure_future(client(n)) for n in range(COUNT)]
    print("started", flush=True)
    await asyncio.wait(clients, timeout=SECONDS)
    print(stats, flush=True)


asyncio.run(main())
