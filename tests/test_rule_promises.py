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


async def _open_promises(tmp_path: Path, *, verbatim: str, summary: str, explicit: str = "") -> list[str]:
    """写入一条本人发言，跑一轮规则整理，返回入账的待兑现约定。"""
    def clock() -> int:
        return _NOW_MS

    db = MaiGODatabase(tmp_path / "promise.sqlite3", clock_ms=clock)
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
        metadata={"promise_content": explicit} if explicit else {},
    )
    synth = ChronicleSynthesizer(
        db,
        identity=IdentityService(db, clock_ms=clock),
        config=SynthesizerConfig(auto_background=False),
        clock_ms=clock,
    )
    try:
        await db.run(lambda c: ExperienceEventRepo(clock_ms=clock).ingest_batch(c, [event]))
        await synth.synthesize_pending()
        repo = PersonaAnchorRepo(clock_ms=clock)
        rows = await db.run(lambda c: repo.list_anchors(c, anchor_type="promise", statuses=["open"]))
        return [row.content for row in rows]
    finally:
        await db.close()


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
        "你答应过我明天直播",
        "你答应过我，明天直播",
        "你约定过我的",
        "你明天直播吧",
        "今晚直播，好吗？",
        "今晚直播，行不行",
        "我不答应，你明天直播吧",
        "我没答应下次直播一定带大家去看海",
        "明天直播还是不播",
        "明天直播不会办了",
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
        "你和我约定好周五修桥",
        "明天直播不会取消",
        "明天直播没取消",
        "明天直播不会停播",
        "别忘了明天直播",
        "今晚直播吗？我答应大家周五修桥",
    ],
)
async def test_rule_mode_keeps_real_promises(tmp_path: Path, verbatim: str) -> None:
    """真正答应下来的话仍要记账，包括字面带否定字、实际没有否定的说法。"""
    summary = verbatim.replace("明天", "次日").replace("今晚", "当晚")
    assert await _open_promises(tmp_path, verbatim=verbatim, summary=summary) == [summary]


async def test_rule_mode_retains_explicit_promise(tmp_path: Path) -> None:
    """接入端写明约定内容时仍沿用原有入账路径。"""
    assert await _open_promises(
        tmp_path, verbatim="我答应过什么？", summary="确认约定", explicit="周五一起修桥"
    ) == ["周五一起修桥"]


async def test_rule_mode_prefers_verbatim_over_summary(tmp_path: Path) -> None:
    """原话没有约定词时才看摘要；原话已经拒绝时，摘要写得再像也不记。"""
    kept = await _open_promises(
        tmp_path / "kept", verbatim="周五我把水族馆建完给你们看", summary="答应大家周五直播把水族馆建完"
    )
    assert kept == ["答应大家周五直播把水族馆建完"]
    refused = await _open_promises(tmp_path / "refused", verbatim="我才不会答应你呢", summary="被群友缠着要答应送皮肤")
    assert refused == []
