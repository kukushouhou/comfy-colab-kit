"""Seekable, bounded reads for archived video posters, including encrypted Drive files."""
from __future__ import annotations

import asyncio
import os
from functools import lru_cache
from typing import Any

from .storage import ArchiveStore, video_thumbnail
from .vault import open_decrypted_output_stream


async def archived_video_thumbnail(
    store: ArchiveStore, asset: dict[str, Any], dek: bytes | bytearray | None,
) -> bytes:
    size = int(asset["size_bytes"])
    key, remote = asset["storage_key"], asset.get("remote_id", "")
    loop = asyncio.get_running_loop()
    block_size = 1024 * 1024

    async def read_block(start: int) -> bytes:
        end = min(size, start + block_size) - 1
        header = f"bytes={start}-{end}"
        if asset.get("encrypted"):
            if not dek:
                return b""
            status, _, chunks = await open_decrypted_output_stream(
                dek, store, key, remote, plain_total_size=size, mime=asset["mime"], range_header=header,
            )
        else:
            status, _, chunks = await store.open_output_stream(key, remote, range_header=header)
        # A store ignoring Range may return the entire file. Never accumulate that response.
        pos = start if status == 206 else 0
        buf = bytearray()
        try:
            async for chunk in chunks:
                if pos + len(chunk) > start:
                    buf.extend(chunk[max(0, start - pos):end + 1 - pos])
                pos += len(chunk)
                if pos > end:
                    break
        finally:
            if hasattr(chunks, "aclose"):
                await chunks.aclose()
        # A short or unsatisfiable response is not a valid prefix of a media block.
        if status not in (200, 206) or len(buf) != end + 1 - start:
            raise OSError("incomplete video range")
        return bytes(buf)

    @lru_cache(maxsize=3)
    def block(start: int) -> bytes:
        # PyAV performs synchronous seeks on a worker. Keep Drive I/O on its owning loop.
        future = asyncio.run_coroutine_threadsafe(read_block(start), loop)
        try:
            return future.result(timeout=60)
        finally:
            future.cancel()

    class Reader:
        pos = 0

        def tell(self) -> int:
            return self.pos

        def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
            self.pos = (0, self.pos, size)[whence] + offset
            if self.pos < 0:
                raise OSError("negative seek")
            return self.pos

        def read(self, count: int) -> bytes:
            if self.pos >= size:
                return b""
            start = self.pos // block_size * block_size
            offset = self.pos - start
            data = block(start)[offset:offset + count]
            self.pos += len(data)
            return data

    try:
        return await asyncio.to_thread(video_thumbnail, Reader())
    finally:
        block.cache_clear()
