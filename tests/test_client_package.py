"""接入端客户端包的测试：接口直接打在真实的 MaiGO 应用上，防止客户端与服务端各改各的。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Callable, Dict, List

import httpx
import pytest
from maigo_client import (
    HttpMaiGOClient,
    MaiGOAuthError,
    MaiGOError,
    MaiGORejected,
    MaiGOUnavailable,
)

from maigo.config import MaiGOConfig
from maigo.server.app import create_app

_NOW_MS = 1_796_800_000_000


def _event(key: str) -> Dict[str, Any]:
    return {
        "idempotency_key": key,
        "branch_id": "demo_game",
        "occurred_at_ms": _NOW_MS,
        "kind": "milestone",
        "actor_role": "self",
        "visibility": "group",
        "summary": "把灯塔盖好了",
    }


def _mock_client(handler: Callable[[httpx.Request], Any], **kwargs: Any) -> HttpMaiGOClient:
    return HttpMaiGOClient("http://maigo.test/", transport=httpx.MockTransport(handler), **kwargs)


@asynccontextmanager
async def _running_app(tmp_path: Path, token: str) -> AsyncIterator[HttpMaiGOClient]:
    """启动真实应用并给出直连它的客户端；服务端的访问令牌固定为 demo-token。"""
    config = MaiGOConfig(db_path=str(tmp_path / "client.sqlite3"), auth_token="demo-token")
    config.synthesizer.auto_background = False
    config.embedding.auto_index = False
    app = create_app(config, clock_ms=lambda: _NOW_MS)
    async with app.router.lifespan_context(app):
        client = HttpMaiGOClient("http://maigo.test", token=token, transport=httpx.ASGITransport(app=app))
        try:
            yield client
        finally:
            await client.close()


async def test_client_methods_match_server_contract(tmp_path: Path) -> None:
    async with _running_app(tmp_path, "demo-token") as client:
        checkout = await client.checkout({"branch_id": "demo_game", "external_session_id": "s1", "kind": "live"})
        checkout_id = checkout["checkout_id"]
        assert (await client.heartbeat(checkout_id, {"save_id": "save-1"}))["ok"] is True

        signal = await client.post_signal(
            checkout_id, {"source_branch": "demo_chat", "content": "往箱子里放一桶水", "idempotency_key": "sig-1"}
        )
        signal_id = signal["signal"]["id"]
        listed = await client.list_signals(checkout_id)
        assert [item["id"] for item in listed["signals"]] == [signal_id]
        assert (await client.patch_signal(checkout_id, signal_id, {"status": "done"}))["status"] == "done"

        assert (await client.post_event(_event("e1")))["accepted"] == 1
        batch = await client.post_events([_event("e1"), _event("e2")])
        assert (batch["accepted"], batch["deduplicated"]) == (1, 1)
        assert (await client.ingest_archive({"branch_id": "demo_game"}))["ok"] is True
        assert (await client.ingest_knowledge({"branch_id": "demo_game"}))["ok"] is True
        assert (await client.upload_media(b"\x89PNG\r\n\x1a\n" + b"\0" * 32))["media_id"]
        assert (await client.post_board_message({**_event("b1"), "to": ["demo_chat"]}))["message_id"] > 0

        context = await client.get_context(
            branch_id="demo_game", target_visibility="group", save_id="save-1", include_topics=False
        )
        again = await client.get_context(
            branch_id="demo_game", target_visibility="group", save_id="save-1", if_brief_etag=context["brief_etag"]
        )
        assert again["stable_unchanged"] is True
        recalled = await client.recall(query="灯塔", target_visibility="group", include_structured=True)
        assert recalled["hits"]

        assert (await client.list_pending_commands("demo_game"))["commands"] == []
        assert "branches" in await client.list_branches()
        assert (await client.checkin(checkout_id, {"ended_at_ms": _NOW_MS}))["checkout_id"] == checkout_id

        # 这三个接口没有现成对象可操作：服务端按业务规则回 404，说明路径与请求体都对得上
        for call in (
            client.resolve_promise(999, note="已完成", branch_id="demo_game"),
            client.consume_topic(999, branch_id="demo_game"),
            client.ack_command("demo_game", "missing", {"status": "completed", "outcome": "done", "message": ""}),
        ):
            with pytest.raises(MaiGORejected) as caught:
                await call
            assert caught.value.status == 404
            assert "999" in str(caught.value) or "missing" in str(caught.value)


async def test_wrong_token_is_auth_error(tmp_path: Path) -> None:
    async with _running_app(tmp_path, "wrong") as client:
        with pytest.raises(MaiGOAuthError) as caught:
            await client.checkout({"branch_id": "demo_game", "external_session_id": "s1"})
        assert caught.value.status == 401


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (403, "{}", MaiGOAuthError),
        (422, "{}", MaiGORejected),
        (302, "{}", MaiGOUnavailable),
        (503, "{}", MaiGOUnavailable),
        (200, "<html>", MaiGOUnavailable),
        (200, "[]", MaiGOUnavailable),
    ],
)
async def test_failures_are_classified(status: int, body: str, expected: type[MaiGOError]) -> None:
    client = _mock_client(lambda _request: httpx.Response(status, text=body))
    try:
        with pytest.raises(MaiGOError) as caught:
            await client.post_event(_event("e1"))
        assert type(caught.value) is expected
        assert caught.value.status == status
    finally:
        await client.close()


async def test_network_error_and_total_timeout_are_unavailable() -> None:
    def refuse(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    async def hang(_request: httpx.Request) -> httpx.Response:
        await asyncio.Event().wait()
        raise AssertionError("不会执行到这里")

    for handler in (refuse, hang):
        client = _mock_client(handler)
        try:
            with pytest.raises(MaiGOUnavailable) as caught:
                await client.heartbeat("co-1", {}, timeout_ms=10)
            assert caught.value.status is None
        finally:
            await client.close()


async def test_batch_writes_get_longer_time_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """签入与批量写入要等整批落盘，时限比实时接口长；单次调用指定的时限优先。"""
    limits: List[float] = []
    real_timeout = asyncio.timeout

    def record_timeout(delay: float) -> asyncio.Timeout:
        limits.append(delay)
        return real_timeout(delay)

    monkeypatch.setattr(asyncio, "timeout", record_timeout)
    client = _mock_client(lambda _request: httpx.Response(200, json={}))
    try:
        await client.heartbeat("co-1", {})
        await client.recall(query="灯塔")
        assert limits == [5.0, 5.0]
        limits.clear()

        await client.checkin("co-1", {})
        await client.post_events([])
        await client.ingest_archive({})
        await client.ingest_knowledge({})
        await client.post_board_message({})
        assert limits == [30.0] * 5
        limits.clear()

        await client.upload_media(b"")
        await client.checkin("co-1", {}, timeout_ms=45_000)
        assert limits == [10.0, 45.0]
    finally:
        await client.close()


async def test_path_segments_are_escaped() -> None:
    paths: List[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.raw_path)
        return httpx.Response(200, json={})

    client = _mock_client(handler)
    try:
        await client.heartbeat("a/b?c", {})
    finally:
        await client.close()
    assert paths == [b"/api/v1/sessions/a%2Fb%3Fc/heartbeat"]


async def test_stream_parses_events_and_skips_keepalive() -> None:
    body = (
        'event: connected\ndata: {"ok": true}\n\n'
        ": keepalive\n\n"
        "event: broken\ndata: not-json\n\n"
        'event: branch_command\r\ndata: {"command_id":\r\ndata: "c1"}\r\n\r\n'
    )
    client = _mock_client(lambda _request: httpx.Response(200, text=body))
    try:
        received = [item async for item in client.stream_notifications()]
    finally:
        await client.close()
    assert received == [("connected", {"ok": True}), ("branch_command", {"command_id": "c1"})]


async def test_stream_failures_are_classified() -> None:
    class BrokenStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b'event: connected\ndata: {"ok": true}\n\n'
            raise httpx.ReadError("断开")

    client = _mock_client(lambda _request: httpx.Response(200, stream=BrokenStream()))
    received: List[str] = []
    try:
        with pytest.raises(MaiGOUnavailable):
            async for name, _data in client.stream_notifications():
                received.append(name)
    finally:
        await client.close()
    assert received == ["connected"]

    client = _mock_client(lambda _request: httpx.Response(401, text="no"))
    try:
        with pytest.raises(MaiGOAuthError):
            await anext(client.stream_notifications())
    finally:
        await client.close()
