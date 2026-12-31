from __future__ import annotations

import asyncio
import sys
from pathlib import Path


async def _copy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    while data := await reader.read(65536):
        writer.write(data)
        await writer.drain()
    writer.write_eof()


async def _forward(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, *, destination: tuple[str, int] = ("proxy", 8088)
) -> None:
    try:
        request = await asyncio.wait_for(reader.read(65536), timeout=10)
        if not request:
            return
        upstream, proxy = await asyncio.wait_for(asyncio.open_connection(*destination), timeout=10)
        try:
            proxy.write(request)
            await proxy.drain()
            async with asyncio.TaskGroup() as group:
                group.create_task(_copy(reader, proxy))
                group.create_task(_copy(upstream, writer))
        finally:
            proxy.close()
    except* OSError:
        pass
    finally:
        writer.close()


async def _serve(ready: Path, port: int) -> None:
    async with await asyncio.start_server(_forward, "127.0.0.1", port) as server:
        ready.touch()
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(_serve(Path(sys.argv[1]), int(sys.argv[2])))
