"""接入端客户端包的断线补发队列测试：发送次序、失败处置与文件损坏时的恢复。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import pytest
from maigo_client import (
    MaiGOAuthError,
    MaiGORejected,
    MaiGOUnavailable,
    PendingItem,
    PendingKind,
    PendingQueue,
)


class _Sender:
    """按编号给出预设失败的发送替身，``on_send`` 用来在发送途中插入动作。"""

    def __init__(self, errors: Optional[Dict[str, BaseException]] = None) -> None:
        self.errors = errors or {}
        self.sent: List[str] = []
        self.on_send: Callable[[str], None] = lambda _key: None

    async def post_event(self, event: Mapping[str, Any]) -> Dict[str, Any]:
        return self._send(str(event["idempotency_key"]))

    async def checkin(self, checkout_id: str, payload: Mapping[str, Any]) -> Dict[str, Any]:
        return self._send(f"checkin:{checkout_id}")

    def _send(self, key: str) -> Dict[str, Any]:
        self.on_send(key)
        if key in self.errors:
            raise self.errors[key]
        self.sent.append(key)
        return {}


def _item(key: str) -> PendingItem:
    return PendingItem(PendingKind.EVENT, key, {"idempotency_key": key, "summary": "把灯塔盖好了"})


def _keys(queue: PendingQueue) -> List[str]:
    return [item.idempotency_key for item in queue.load()]


async def test_replay_sends_in_order_and_drops_only_rejected(tmp_path: Path) -> None:
    queue = PendingQueue(tmp_path / "data" / "pending.jsonl")
    for key in ("a", "bad", "down", "after"):
        queue.append(_item(key))
    queue.append(PendingItem(PendingKind.CHECKIN, "checkin:co-1", {"ended_at_ms": 1}, checkout_id="co-1"))
    sender = _Sender({"bad": MaiGORejected("HTTP 422", status=422), "down": MaiGOUnavailable("断网")})

    result = await queue.replay(sender)

    assert (result.sent, [item.idempotency_key for item, _exc in result.rejected]) == (1, ["bad"])
    assert type(result.error) is MaiGOUnavailable
    assert _keys(queue) == ["down", "after", "checkin:co-1"]

    sender.errors.clear()
    result = await queue.replay(sender)
    assert result.error is None
    assert sender.sent == ["a", "down", "after", "checkin:co-1"]
    assert queue.load() == []


async def test_replay_keeps_everything_on_auth_error(tmp_path: Path) -> None:
    queue = PendingQueue(tmp_path / "pending.jsonl")
    queue.append(_item("a"))
    queue.append(_item("b"))

    result = await queue.replay(_Sender({"a": MaiGOAuthError("HTTP 401", status=401)}))

    assert isinstance(result.error, MaiGOAuthError)
    assert _keys(queue) == ["a", "b"]


async def test_items_appended_during_replay_are_kept(tmp_path: Path) -> None:
    queue = PendingQueue(tmp_path / "pending.jsonl")
    queue.append(_item("a"))
    sender = _Sender()
    sender.on_send = lambda _key: queue.append(_item("new"))

    await queue.replay(sender)

    assert _keys(queue) == ["new"]


async def test_cancelled_replay_removes_finished_items(tmp_path: Path) -> None:
    queue = PendingQueue(tmp_path / "pending.jsonl")
    queue.append(_item("a"))
    queue.append(_item("b"))

    with pytest.raises(asyncio.CancelledError):
        await queue.replay(_Sender({"b": asyncio.CancelledError()}))

    assert _keys(queue) == ["b"]


def test_queue_survives_broken_lines_and_half_written_tail(tmp_path: Path) -> None:
    path = tmp_path / "pending.jsonl"
    good = {"kind": "event", "idempotency_key": "a", "payload": {"summary": "一行\u2028还是一行"}}
    path.write_text(
        json.dumps(good, ensure_ascii=False) + '\n[]\n{"kind": "other"}\n{"kind": "event", "idem', encoding="utf-8"
    )
    queue = PendingQueue(path)

    queue.append(_item("b"))

    assert _keys(queue) == ["a", "b"]
    assert queue.load()[0].payload == good["payload"]
