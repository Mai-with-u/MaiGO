"""规则整理模式下，从本人发言提取约定的判断用例。"""

from __future__ import annotations

from pathlib import Path

import pytest

from maigo.config import SynthesizerConfig
from maigo.core.digest import ChronicleSynthesizer
from maigo.core.identity import IdentityService
from maigo.core.models import NewExperienceEvent
from maigo.storage.db import MaiGODatabase
from maigo.storage.repos import ExperienceEventRepo, PersonaAnchorRepo

_NOW_MS = 1_796_529_600_000


async def _open_promises(tmp_path: Path, *, verbatim: str, summary: str) -> list[str]:
    """写入一条本人发言，跑一轮规则整理，返回入账的待兑现约定。"""
    db = MaiGODatabase(tmp_path / "promise.sqlite3", clock_ms=lambda: _NOW_MS)
    await db.initialize()
    event = NewExperienceEvent(
        idempotency_key="promise-1",
        branch_id="maibot",
        occurred_at_ms=_NOW_MS - 60_000,
        kind="speech",
        actor_role="self",
        visibility="group",
        summary=summary,
        verbatim=verbatim,
    )
    await db.run(lambda c: ExperienceEventRepo().ingest_batch(c, [event]))
    synth = ChronicleSynthesizer(
        db,
        identity=IdentityService(db, clock_ms=lambda: _NOW_MS),
        config=SynthesizerConfig(auto_background=False),
        clock_ms=lambda: _NOW_MS,
    )
    await synth.synthesize_pending()
    rows = await db.run(lambda c: PersonaAnchorRepo().list_anchors(c, anchor_type="promise", statuses=["open"]))
    return [row.content for row in rows]


@pytest.mark.parametrize(
    "verbatim",
    [
        "我才不会答应你呢",
        "我没答应过这件事",
        "你什么时候答应过我了",
        "你答应过我的",
        "谁答应你了",
        "这个我答应不了",
        "今晚直播取消了",
        "明天直播吗？",
        "我们没有约定过",
    ],
)
async def test_rule_mode_ignores_refusals_and_questions(tmp_path: Path, verbatim: str) -> None:
    """拒绝、否认、提问和说对方答应过的话，都不能记成主播自己的约定。"""
    assert await _open_promises(tmp_path, verbatim=verbatim, summary="和群友闲聊") == []


@pytest.mark.parametrize(
    "verbatim",
    [
        "答应你，周五直播把水族馆建完",
        "没问题答应你",
        "忍不住答应了大家",
        "跟你约定好周末一起修桥",
        "你放心我答应你",
        "我没说不行，这件事我答应了",
        "明天直播不取消",
        "下次直播一定带大家去看海",
    ],
)
async def test_rule_mode_keeps_real_promises(tmp_path: Path, verbatim: str) -> None:
    """真正答应下来的话仍要记账，包括字面带否定字、实际没有否定的说法。"""
    assert await _open_promises(tmp_path, verbatim=verbatim, summary="和群友闲聊") == ["和群友闲聊"]


async def test_rule_mode_prefers_verbatim_over_summary(tmp_path: Path) -> None:
    """原话没有约定词时才看摘要；原话已经拒绝时，摘要写得再像也不记。"""
    kept = await _open_promises(
        tmp_path / "kept", verbatim="周五我把水族馆建完给你们看", summary="答应大家周五直播把水族馆建完"
    )
    assert kept == ["答应大家周五直播把水族馆建完"]
    refused = await _open_promises(tmp_path / "refused", verbatim="我才不会答应你呢", summary="被群友缠着要答应送皮肤")
    assert refused == []
