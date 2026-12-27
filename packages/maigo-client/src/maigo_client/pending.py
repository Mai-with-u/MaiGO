"""断线补发队列：发送前先写进 JSONL 文件，MaiGO 恢复后按入队次序补发。"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, Dict, List, Optional, Protocol, Tuple

from maigo_client.errors import MaiGOAuthError, MaiGOError, MaiGORejected

logger = logging.getLogger(__name__)


class PendingKind(StrEnum):
    """待补发内容的种类，决定走哪个接口。"""

    EVENT = "event"
    CHECKIN = "checkin"


@dataclass(frozen=True, slots=True)
class PendingItem:
    """一条待补发内容；``checkout_id`` 只有签入才需要。"""

    kind: PendingKind
    idempotency_key: str
    payload: Dict[str, Any]
    checkout_id: str = ""


@dataclass(slots=True)
class ReplayResult:
    """一轮补发的结果。

    ``rejected`` 是被服务端拒收、已从队列去掉的条目；``error`` 是让本轮提前停下的原因，
    为 :class:`MaiGOAuthError` 时应等人修正令牌后再补发。
    """

    sent: int = 0
    rejected: List[Tuple[PendingItem, MaiGORejected]] = field(default_factory=list)
    error: Optional[MaiGOError] = None


class PendingSender(Protocol):
    """补发用到的客户端方法。"""

    async def post_event(self, event: Mapping[str, Any]) -> Dict[str, Any]: ...

    async def checkin(self, checkout_id: str, payload: Mapping[str, Any]) -> Dict[str, Any]: ...


class PendingQueue:
    """一个 JSONL 文件上的待补发队列，只供单个进程、单个事件循环使用。

    文件读写是同步的小操作。读取剩余内容与重写文件之间没有 ``await``，
    因此补发期间新入队的条目不会被覆盖。
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._replay_lock = asyncio.Lock()

    def load(self) -> List[PendingItem]:
        """按入队次序读出全部条目；读不出来的行记日志后跳过，不挡住其余行。"""
        try:
            text = self._path.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            return []
        items: List[PendingItem] = []
        # 只按换行切：正文里的 U+2028 等字符不会被 JSON 转义，splitlines 会把一条切成两半
        for number, line in enumerate(text.split("\n"), start=1):
            if not line.strip():
                continue
            item = _parse_line(line)
            if item is None:
                # 不记正文，里面可能有私聊原话
                logger.warning("MaiGO 待补发队列第 %d 行读不出来，已跳过", number)
                continue
            items.append(item)
        return items

    def append(self, item: PendingItem) -> None:
        """追加一条到队尾；写失败抛 ``OSError``，由接入端决定怎么处理。"""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        line = _to_line(item)
        with self._path.open("a+b") as handle:
            # 上次写到一半就退出时末尾没有换行，先补上，避免新条目跟坏行粘在一起
            if handle.seek(0, os.SEEK_END) > 0:
                handle.seek(-1, os.SEEK_END)
                if handle.read(1) != b"\n":
                    line = "\n" + line
            handle.write(line.encode("utf-8"))

    async def replay(self, client: PendingSender) -> ReplayResult:
        """按次序补发一轮；同一队列同时只跑一轮。

        被拒收的条目丢弃，继续发下一条；令牌有问题或服务暂不可用时停下，
        这一条与后面的全部保留。进程中途退出时，已发出的条目会在下次重发，依赖服务端去重。
        """
        async with self._replay_lock:
            result = ReplayResult()
            try:
                for item in self.load():
                    try:
                        await _send(client, item)
                    except MaiGOAuthError as exc:
                        result.error = exc
                        break
                    except MaiGORejected as exc:
                        result.rejected.append((item, exc))
                    except MaiGOError as exc:
                        result.error = exc
                        break
                    else:
                        result.sent += 1
            finally:
                # 被取消时也先去掉已处理的条目。重新读一遍再去掉开头部分，
                # 保住补发期间追加到队尾的条目
                handled = result.sent + len(result.rejected)
                if handled:
                    self._rewrite(self.load()[handled:])
            return result

    def _rewrite(self, items: Sequence[PendingItem]) -> None:
        """用剩余条目替换文件；先写临时文件，避免中途退出留下半个队列。"""
        if not items:
            self._path.unlink(missing_ok=True)
            return
        tmp = self._path.with_name(self._path.name + ".tmp")
        tmp.write_text("".join(_to_line(item) for item in items), encoding="utf-8", newline="\n")
        os.replace(tmp, self._path)


async def _send(client: PendingSender, item: PendingItem) -> None:
    if item.kind is PendingKind.CHECKIN:
        await client.checkin(item.checkout_id, item.payload)
    else:
        await client.post_event(item.payload)


def _to_line(item: PendingItem) -> str:
    data: Dict[str, Any] = {
        "kind": item.kind.value,
        "idempotency_key": item.idempotency_key,
        "payload": item.payload,
    }
    if item.checkout_id:
        data["checkout_id"] = item.checkout_id
    return json.dumps(data, ensure_ascii=False) + "\n"


def _parse_line(line: str) -> Optional[PendingItem]:
    """把一行还原成条目；种类不认识、缺编号或正文不是对象时返回 None。"""
    try:
        data = json.loads(line)
        kind = PendingKind(data["kind"])
        key, payload = data["idempotency_key"], data["payload"]
        checkout_id = data.get("checkout_id", "")
    except (ValueError, KeyError, TypeError):
        return None
    if not isinstance(key, str) or not key or not isinstance(payload, dict) or not isinstance(checkout_id, str):
        return None
    if kind is PendingKind.CHECKIN and not checkout_id:
        return None
    return PendingItem(kind=kind, idempotency_key=key, payload=payload, checkout_id=checkout_id)
