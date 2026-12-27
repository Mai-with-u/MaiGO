"""MaiGO HTTP 接口的异步客户端。

只负责把请求发出去、把失败归类；上报什么、背景怎么放进提示词由接入端决定。
请求体按协议原样透传，协议新增字段时不需要跟着改这里。
"""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import AsyncGenerator, Mapping, Sequence
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

import httpx

from maigo_client.errors import MaiGOUnavailable, error_for_status

# 实时接口的默认总时限：覆盖心跳、取背景与查记忆，避免拖慢接入端主循环
DEFAULT_REQUEST_TIMEOUT_MS = 5_000
# 签入与批量写入的默认总时限：服务端要等整批落盘才返回
DEFAULT_HEAVY_WRITE_TIMEOUT_MS = 30_000
# 传图的最低默认时限
_MEDIA_TIMEOUT_MS = 10_000
# 服务端每 15 秒发一次保活，连续 45 秒收不到任何内容即认为连接已失效
DEFAULT_STREAM_IDLE_TIMEOUT_MS = 45_000
_STREAM_CONNECT_TIMEOUT_S = 5.0
_ERROR_DETAIL_MAX_CHARS = 300


class HttpMaiGOClient:
    """MaiGO 接口客户端，所有方法都要在事件循环里调用。

    成功时返回响应的 JSON 对象；失败时抛 :class:`MaiGOError` 的子类。
    ``trust_env`` 控制是否读取系统代理变量。MaiGO 通常在本机或局域网，默认不走代理。
    ``transport`` 供测试替换网络层。
    """

    def __init__(
        self,
        base_url: str,
        *,
        token: str = "",
        timeout_ms: int = DEFAULT_REQUEST_TIMEOUT_MS,
        heavy_write_timeout_ms: Optional[int] = None,
        stream_idle_timeout_ms: int = DEFAULT_STREAM_IDLE_TIMEOUT_MS,
        trust_env: bool = False,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ) -> None:
        self._base_url = base_url.strip().rstrip("/")
        clean_token = token.strip()
        self._headers: Dict[str, str] = {"Authorization": f"Bearer {clean_token}"} if clean_token else {}
        self._timeout_ms = max(500, int(timeout_ms))
        # 没有单独指定时，重写入的时限不低于常规时限
        self._heavy_write_timeout_ms = (
            max(500, int(heavy_write_timeout_ms))
            if heavy_write_timeout_ms is not None
            else max(self._timeout_ms, DEFAULT_HEAVY_WRITE_TIMEOUT_MS)
        )
        self._stream_idle_timeout_ms = stream_idle_timeout_ms
        self._trust_env = trust_env
        self._transport = transport
        self._http: Optional[httpx.AsyncClient] = None

    @property
    def base_url(self) -> str:
        """服务端根地址。"""
        return self._base_url

    @property
    def timeout_ms(self) -> int:
        """实时接口的默认总时限（毫秒）。"""
        return self._timeout_ms

    @property
    def heavy_write_timeout_ms(self) -> int:
        """签入与批量写入的默认总时限（毫秒）。"""
        return self._heavy_write_timeout_ms

    # ---- 场次 ----

    async def checkout(self, payload: Mapping[str, Any], *, timeout_ms: Optional[int] = None) -> Dict[str, Any]:
        """签出一个场次，返回场次编号、背景、约定、话题与人物档案。"""
        return await self._request("POST", "/api/v1/sessions/checkout", body=payload, timeout_ms=timeout_ms)

    async def heartbeat(
        self, checkout_id: str, payload: Mapping[str, Any], *, timeout_ms: Optional[int] = None
    ) -> Dict[str, Any]:
        """上报场次仍在进行，并回写环节、存档与已聊话题。"""
        path = f"/api/v1/sessions/{_segment(checkout_id)}/heartbeat"
        return await self._request("POST", path, body=payload, timeout_ms=timeout_ms)

    async def checkin(
        self, checkout_id: str, payload: Mapping[str, Any], *, timeout_ms: Optional[int] = None
    ) -> Dict[str, Any]:
        """签入一个场次，回传纪要、约定进展与人物互动。"""
        path = f"/api/v1/sessions/{_segment(checkout_id)}/checkin"
        return await self._request("POST", path, body=payload, timeout_ms=timeout_ms or self._heavy_write_timeout_ms)

    # ---- 上报 ----

    async def post_event(self, event: Mapping[str, Any], *, timeout_ms: Optional[int] = None) -> Dict[str, Any]:
        """上报一条原始事件。"""
        return await self._request("POST", "/api/v1/events", body=event, timeout_ms=timeout_ms)

    async def post_events(
        self, events: Sequence[Mapping[str, Any]], *, timeout_ms: Optional[int] = None
    ) -> Dict[str, Any]:
        """批量上报原始事件；服务端按 ``idempotency_key`` 去重。其中一条格式不对时整批被拒收。"""
        return await self._request(
            "POST",
            "/api/v1/events",
            body={"events": list(events)},
            timeout_ms=timeout_ms or self._heavy_write_timeout_ms,
        )

    async def ingest_archive(self, payload: Mapping[str, Any], *, timeout_ms: Optional[int] = None) -> Dict[str, Any]:
        """按场次批量写入原件书库。"""
        return await self._request(
            "POST", "/api/v1/archive/ingest", body=payload, timeout_ms=timeout_ms or self._heavy_write_timeout_ms
        )

    async def ingest_knowledge(self, payload: Mapping[str, Any], *, timeout_ms: Optional[int] = None) -> Dict[str, Any]:
        """批量写入实体与关系事实。"""
        return await self._request(
            "POST", "/api/v1/knowledge/ingest", body=payload, timeout_ms=timeout_ms or self._heavy_write_timeout_ms
        )

    async def upload_media(self, image_bytes: bytes, *, timeout_ms: Optional[int] = None) -> Dict[str, Any]:
        """上传一张临时图片，返回 ``media_id``；图片格式由服务端按文件头判定。"""
        body = {"image_base64": base64.b64encode(image_bytes).decode("ascii")}
        return await self._request(
            "POST", "/api/v1/media", body=body, timeout_ms=timeout_ms or max(self._timeout_ms, _MEDIA_TIMEOUT_MS)
        )

    async def post_board_message(
        self, payload: Mapping[str, Any], *, timeout_ms: Optional[int] = None
    ) -> Dict[str, Any]:
        """在留言板上贴一条提及别的端的留言。"""
        return await self._request(
            "POST", "/api/v1/board/messages", body=payload, timeout_ms=timeout_ms or self._heavy_write_timeout_ms
        )

    # ---- 背景、回忆与约定 ----

    async def get_context(
        self,
        *,
        branch_id: str,
        target_visibility: str = "public",
        save_id: str = "",
        if_brief_etag: str = "",
        include_topics: bool = True,
        timeout_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """取背景；带上次的 ``brief_etag`` 时，没变化的稳定背景不会重复下发。

        响应里的留言会被服务端记为已读。
        """
        params = {"branch_id": branch_id, "target_visibility": target_visibility}
        if save_id:
            params["save_id"] = save_id
        if if_brief_etag:
            params["if_brief_etag"] = if_brief_etag
        if not include_topics:
            params["include_topics"] = "false"
        return await self._request("GET", "/api/v1/views/context", params=params, timeout_ms=timeout_ms)

    async def recall(
        self,
        *,
        query: str,
        days: int = 30,
        limit: int = 5,
        target_visibility: str = "public",
        branch_id: str = "",
        high_confidence_only: bool = False,
        include_structured: bool = False,
        timeout_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """按关键词查跨端记忆；默认值与服务端一致。"""
        params = {
            "query": query,
            "days": str(int(days)),
            "limit": str(int(limit)),
            "target_visibility": target_visibility,
        }
        if branch_id.strip():
            params["branch_id"] = branch_id.strip()
        if high_confidence_only:
            params["high_confidence_only"] = "true"
        if include_structured:
            params["include_structured"] = "true"
        return await self._request("GET", "/api/v1/views/recall", params=params, timeout_ms=timeout_ms)

    async def resolve_promise(
        self,
        anchor_id: int,
        *,
        status: str = "closed",
        note: str = "",
        branch_id: str = "",
        timeout_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """把一条约定标记为已兑现（``closed``）或作废（``void``）。"""
        body = {"status": status, "note": note, "branch_id": branch_id}
        return await self._request(
            "POST", f"/api/v1/promises/{int(anchor_id)}/resolve", body=body, timeout_ms=timeout_ms
        )

    async def consume_topic(self, topic_id: int, *, branch_id: str, timeout_ms: Optional[int] = None) -> Dict[str, Any]:
        """标记某条话题已在本端聊过。"""
        path = f"/api/v1/topics/{int(topic_id)}/consume"
        return await self._request("POST", path, body={"branch_id": branch_id}, timeout_ms=timeout_ms)

    # ---- 场次实时信令 ----

    async def list_signals(
        self,
        checkout_id: str,
        *,
        direction: str = "to_live",
        after_id: int = 0,
        statuses: str = "pending,delivered",
        timeout_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """按编号增量拉取一个场次的实时信令。"""
        params = {"after_id": str(max(0, int(after_id)))}
        if direction:
            params["direction"] = direction
        if statuses:
            params["statuses"] = statuses
        path = f"/api/v1/sessions/{_segment(checkout_id)}/signals"
        return await self._request("GET", path, params=params, timeout_ms=timeout_ms)

    async def post_signal(
        self, checkout_id: str, payload: Mapping[str, Any], *, timeout_ms: Optional[int] = None
    ) -> Dict[str, Any]:
        """向一个场次投递实时信令。"""
        path = f"/api/v1/sessions/{_segment(checkout_id)}/signals"
        return await self._request("POST", path, body=payload, timeout_ms=timeout_ms)

    async def patch_signal(
        self, checkout_id: str, signal_id: int, payload: Mapping[str, Any], *, timeout_ms: Optional[int] = None
    ) -> Dict[str, Any]:
        """回写一条实时信令的处理状态。"""
        path = f"/api/v1/sessions/{_segment(checkout_id)}/signals/{int(signal_id)}"
        return await self._request("PATCH", path, body=payload, timeout_ms=timeout_ms)

    # ---- 跨端控制指令 ----

    async def list_pending_commands(self, branch_id: str, *, timeout_ms: Optional[int] = None) -> Dict[str, Any]:
        """拉取发给本端、还没处理的控制指令。"""
        path = f"/api/v1/branches/{_segment(branch_id)}/commands/pending"
        return await self._request("GET", path, timeout_ms=timeout_ms)

    async def ack_command(
        self, branch_id: str, command_id: str, payload: Mapping[str, Any], *, timeout_ms: Optional[int] = None
    ) -> Dict[str, Any]:
        """回执一条控制指令的执行结果。"""
        path = f"/api/v1/branches/{_segment(branch_id)}/commands/{_segment(command_id)}/ack"
        return await self._request("POST", path, body=payload, timeout_ms=timeout_ms)

    # ---- 状态与通知 ----

    async def list_branches(self, *, timeout_ms: Optional[int] = None) -> Dict[str, Any]:
        """查询各接入端的在线状态与近期场次。"""
        return await self._request("GET", "/api/v1/dashboard/branches", timeout_ms=timeout_ms)

    async def stream_notifications(self) -> AsyncGenerator[Tuple[str, Dict[str, Any]], None]:
        """订阅实时通知流，逐条产出 ``(事件名, 数据)``；正文不是 JSON 对象的通知跳过。

        服务端正常关流时迭代结束，断线时抛 :class:`MaiGOUnavailable`；要不要重连由接入端决定。
        """
        timeout = httpx.Timeout(_STREAM_CONNECT_TIMEOUT_S, read=self._stream_idle_timeout_ms / 1000)
        try:
            async with self._client().stream(
                "GET", f"{self._base_url}/api/v1/stream/notifications", headers=self._headers, timeout=timeout
            ) as response:
                if not response.is_success:
                    await response.aread()
                    raise error_for_status(response.status_code, response.text[:_ERROR_DETAIL_MAX_CHARS])
                event_name = "message"
                data_lines: List[str] = []
                async for line in response.aiter_lines():
                    if not line:
                        # 空行表示一条通知结束；只有保活注释时没有正文，不产出
                        data = _json_object("\n".join(data_lines)) if data_lines else None
                        if data is not None:
                            yield event_name, data
                        event_name, data_lines = "message", []
                    elif line.startswith("event:"):
                        event_name = line[len("event:") :].strip() or "message"
                    elif line.startswith("data:"):
                        data_lines.append(line[len("data:") :].removeprefix(" "))
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            raise MaiGOUnavailable(f"MaiGO 通知流中断：{type(exc).__name__}: {exc}") from exc

    async def close(self) -> None:
        """关闭连接池，可重复调用。"""
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    def _client(self) -> httpx.AsyncClient:
        """首次请求时才建连接池，允许在事件循环启动前完成装配。"""
        if self._http is None:
            self._http = httpx.AsyncClient(transport=self._transport, trust_env=self._trust_env)
        return self._http

    async def _request(
        self,
        method: str,
        path: str,
        *,
        body: Optional[Mapping[str, Any]] = None,
        params: Optional[Mapping[str, str]] = None,
        timeout_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """发一次请求并归类失败；时限覆盖从建连到读完响应的全过程。"""
        limit_ms = self._timeout_ms if timeout_ms is None else max(1, int(timeout_ms))
        try:
            # httpx 的超时按建连、读、写分别计，慢速响应可能远超预期，所以在外层统一计总时限
            async with asyncio.timeout(limit_ms / 1000):
                response = await self._client().request(
                    method,
                    f"{self._base_url}{path}",
                    json=None if body is None else dict(body),
                    params=params,
                    headers=self._headers,
                    timeout=None,
                )
        except TimeoutError as exc:
            raise MaiGOUnavailable(f"MaiGO {method} {path} 超过 {limit_ms} 毫秒未完成") from exc
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            raise MaiGOUnavailable(f"MaiGO {method} {path} 不可达：{type(exc).__name__}: {exc}") from exc
        if not response.is_success:
            raise error_for_status(response.status_code, response.text[:_ERROR_DETAIL_MAX_CHARS])
        data = _json_object(response.text)
        if data is None:
            raise MaiGOUnavailable(f"MaiGO {method} {path} 的响应不是 JSON 对象", status=response.status_code)
        return data


def _segment(value: str) -> str:
    """转义路径里的编号，避免其中的斜杠或问号改变请求地址。"""
    return quote(value, safe="")


def _json_object(text: str) -> Optional[Dict[str, Any]]:
    """解析 JSON 对象；不是合法 JSON 或不是对象时返回 None，由调用处决定报错还是跳过。"""
    try:
        data = json.loads(text)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None
