"""数据库操作被取消时的连接安全测试。"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from pathlib import Path

import pytest

from maigo.storage import MaiGODatabase


async def test_cancelled_run_finishes_worker_before_close(tmp_path: Path) -> None:
    """操作被取消后，必须等工作线程用完连接并回滚，才轮到关库，否则会在使用中的连接上关闭而崩溃。"""
    db_path = tmp_path / "cancel.sqlite3"
    db = MaiGODatabase(db_path)
    await db.run(lambda c: c.execute("CREATE TABLE cancel_probe (value INTEGER)"))
    started = threading.Event()
    release = threading.Event()
    rows_seen: list[int] = []

    def _slow_write(conn: sqlite3.Connection) -> None:
        conn.execute("INSERT INTO cancel_probe VALUES (1)")
        started.set()
        release.wait(timeout=10)
        rows_seen.append(conn.execute("SELECT COUNT(*) FROM cancel_probe").fetchone()[0])

    writer = asyncio.create_task(db.run(_slow_write))
    closer: asyncio.Task[None] | None = None
    try:
        assert await asyncio.to_thread(started.wait, 10)
        writer.cancel()
        closer = asyncio.create_task(db.close())
        # 工作线程还没用完连接，关库必须一直等着
        done, _ = await asyncio.wait({closer}, timeout=0.2)
        assert not done
    finally:
        release.set()
        if closer is not None:
            await closer

    with pytest.raises(asyncio.CancelledError):
        await writer
    # 取消前已开始的写入能在完好的连接上跑完，但整笔事务要回滚
    assert rows_seen == [1]
    assert await db.run(lambda c: c.execute("SELECT COUNT(*) FROM cancel_probe").fetchone()[0]) == 0
    await db.close()
