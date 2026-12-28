"""共享精力在跨端切换、重启及跨日时应保持同一口径。"""

from pathlib import Path

import httpx

from maigo.config import MaiGOConfig, SynthesizerConfig
from maigo.server import create_app


async def test_energy_follows_real_activity_across_hosts(tmp_path: Path) -> None:
    now = 1_800_000_000_000
    config = MaiGOConfig(db_path=str(tmp_path / "energy.db"), synthesizer=SynthesizerConfig(auto_background=False))
    def clock() -> int:
        return now

    for attempt in range(2):
        app = create_app(config, clock_ms=clock)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            async def get_energy() -> dict[str, int]:
                return (await client.get("/api/v1/views/energy")).json()

            if attempt:
                assert (await get_energy())["energy"] == 64
                # 心跳停止后陈旧场次不再占用身体，休息逐步恢复。
                now += 60 * 60_000
                assert (await get_energy())["energy"] == 74
                assert not (await get_energy())["busy"]
                continue
            assert (await get_energy())["energy"] == 100
            live = (await client.post("/api/v1/sessions/checkout", json={
                "branch_id": "studio", "external_session_id": "visit", "kind": "live",
            })).json()
            assert live["energy"] == 100
            now += 60 * 60_000
            beat = "/api/v1/sessions/" + live["checkout_id"] + "/heartbeat"
            assert (await client.post(beat, json={})).json()["energy"] == 82
            game = (await client.post("/api/v1/sessions/checkout", json={
                "branch_id": "player", "external_session_id": "save", "kind": "rehearsal",
            })).json()
            assert game["energy"] == 82
            now += 60 * 60_000
            for checkout in (live, game):
                url = "/api/v1/sessions/" + checkout["checkout_id"] + "/heartbeat"
                await client.post(url, json={})
            for branch in ("chat", "reader"):
                view = (await client.get("/api/v1/views/context", params={"branch_id": branch})).json()
                assert view["energy"] == 64
                assert "精力一般" in view["live_context"] and "精力一般" not in view["stable_brief"]
            assert (await get_energy())["busy"]


async def test_energy_ignores_private_and_counts_sighting_once(tmp_path: Path) -> None:
    now = 1_800_000_000_000
    app = create_app(MaiGOConfig(db_path=str(tmp_path / "energy.db"),
                                 synthesizer=SynthesizerConfig(auto_background=False)), clock_ms=lambda: now)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        for i, vis in enumerate(("private", "group", "group")):
            event = dict(branch_id="reader", idempotency_key=f"read-{i}", kind="browsed", visibility=vis,
                         summary="看到一条新消息", actor_role="system", occurred_at_ms=now,
                         metadata={"sighting_direct": True})
            assert (await client.post("/api/v1/events", json=event)).status_code == 200
            assert (await client.get("/api/v1/views/energy")).json()["energy"] == (100 if i == 0 else 99)
