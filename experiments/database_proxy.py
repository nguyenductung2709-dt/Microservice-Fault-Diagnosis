"""A fixed-latency TCP hop for the local diagnostic testbed.

Delay only database response chunks; never inspect or log application payloads.
The baseline delay is shared; a bounded, owned policy can temporarily increase it.
"""

import asyncio
import json
import math
import os
from pathlib import Path
import time


POLICY_PATH = Path("/tmp/rca-database-delay.json")


def effective_delay(default):
    try:
        policy = json.loads(POLICY_PATH.read_text())
        expires, delay = float(policy["expires_unix"]), float(policy["delay_ms"]) / 1000
        if math.isfinite(expires) and math.isfinite(delay) and expires > time.time() and 0 <= delay <= 1:
            return delay
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return default


async def forward(reader, writer, delay=0):
    try:
        while data := await reader.read(65536):
            if delay:
                await asyncio.sleep(effective_delay(delay))
            writer.write(data)
            await writer.drain()
        if writer.can_write_eof():
            writer.write_eof()
            await writer.drain()
    except (ConnectionError, OSError):
        pass


async def connection(reader, writer, host, port, delay):
    backend = None
    tasks = []
    try:
        upstream, backend = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=5)
        tasks = [asyncio.create_task(forward(reader, backend)),
                 asyncio.create_task(forward(upstream, writer, delay))]
        await asyncio.gather(*tasks)
    except (ConnectionError, OSError, TimeoutError):
        pass
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for stream in (writer, backend):
            if stream is not None:
                stream.close()
                try:
                    await stream.wait_closed()
                except (ConnectionError, OSError):
                    pass


async def main():
    host = os.getenv("DATABASE_HOST", "mongodb-profile")
    port = int(os.getenv("DATABASE_PORT", "27017"))
    delay = float(os.getenv("RESPONSE_DELAY_MS", "20")) / 1000
    if not 0 <= delay <= 1:
        raise ValueError("RESPONSE_DELAY_MS must be between 0 and 1000")
    server = await asyncio.start_server(lambda r, w: connection(r, w, host, port, delay), "0.0.0.0", 27017)
    print(f"Database TCP hop listening on 27017; response-chunk delay={delay * 1000:g}ms", flush=True)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
