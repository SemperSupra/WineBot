#!/usr/bin/env python3
"""Bounded TCP ingress for the isolated Wine service; no configurable targets.

Docker publishes ports through a default-gateway network. Only this small
process joins that network. It has no state volumes or API credentials and
can forward only the two fixed WineBot service ports, including WebSockets.
"""

import asyncio
import contextlib

PORTS = (8000, 6080)
MAX_CONNECTIONS = 64
BUFFER_BYTES = 65536
ACTIVE: set[asyncio.Task] = set()


async def copy_stream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    while data := await reader.read(BUFFER_BYTES):
        writer.write(data)
        await writer.drain()
    if writer.can_write_eof():
        writer.write_eof()
        await writer.drain()


async def relay(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, port: int):
    task = asyncio.current_task()
    if task is None or len(ACTIVE) >= MAX_CONNECTIONS:
        writer.close()
        return
    ACTIVE.add(task)
    upstream = None
    pumps = []
    try:
        # The destination is fixed in code, never supplied by a client or URL.
        upstream_reader, upstream = await asyncio.wait_for(
            asyncio.open_connection("winebot", port, limit=BUFFER_BYTES), timeout=5
        )
        pumps = [asyncio.create_task(copy_stream(reader, upstream)),
                 asyncio.create_task(copy_stream(upstream_reader, writer))]
        await asyncio.gather(*pumps)
    except (OSError, TimeoutError, ConnectionError):
        # Never log data, addresses, request URLs, tokens, or exception strings.
        pass
    finally:
        for pump in pumps:
            if not pump.done():
                pump.cancel()
        if pumps:
            await asyncio.gather(*pumps, return_exceptions=True)
        for stream in (writer, upstream):
            if stream:
                stream.close()
                with contextlib.suppress(OSError, TimeoutError):
                    await asyncio.wait_for(stream.wait_closed(), timeout=2)
        ACTIVE.discard(task)


async def main():
    servers = []
    for port in PORTS:
        server = await asyncio.start_server(
            lambda reader, writer, port=port: relay(reader, writer, port),
            "0.0.0.0", port, limit=BUFFER_BYTES, backlog=32,
        )
        servers.append(server)
    print("WINEBOT_INGRESS stage=ready", flush=True)
    await asyncio.gather(*(server.serve_forever() for server in servers))


if __name__ == "__main__":
    asyncio.run(main())
