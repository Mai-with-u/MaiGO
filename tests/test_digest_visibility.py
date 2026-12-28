"""日内整理的可见范围隔离测试：整理模型不听话时，私聊内容也不能进公开与群聊视图。"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Sequence

import pytest

from maigo.config import SynthesizerConfig
from maigo.core import (
    AnchorCandidate,
    ChronicleSynthesizer,
    HybridRecallService,
    IdentityService,
    SlotSynthesisDraft,
    ViewProjector,
)
from maigo.core.digest_rules import ArcCandidate, TopicCandidate, compute_day_and_slot
from maigo.core.models import DailyChronicleRow, ExperienceEventRow, LifeArcRow, PersonaAnchorRow
from maigo.storage import MaiGODatabase, NewExperienceEvent
from maigo.storage.repos import (
    DailyChronicleRepo,
    ExperienceEventRepo,
    LifeArcRepo,
    PersonaAnchorRepo,
    TopicSeedRepo,
)

# 2026-12-06 10:00（UTC+8），落在上午时段
_NOW_MS = 1_796_522_400_000
_DAY_KEY = "2026-12-06"
_PUBLIC_TEXT = "公开标记甲"
_GROUP_TEXT = "群聊标记乙"
_PRIVATE_TEXT = "私聊标记丙"


@dataclass
class EchoEverywhereLLM:
    """不听话的假整理器：把这次请求里看到的一切原样写进每一个输出字段。"""

    # 第几次请求（从 1 开始）返回 None，用来模拟接口超时
    fail_on_call: Optional[int] = None
    seen_events: List[List[str]] = field(default_factory=list)
    seen_background: List[str] = field(default_factory=list)

    async def summarize_slot_with_context(
        self,
        *,
        day_key: str,
        slot_key: str,
        events: Sequence[ExperienceEventRow],
        existing_stances: Sequence[PersonaAnchorRow] = (),
        existing_arcs: Sequence[LifeArcRow] = (),
        persona_name: str = "",
    ) -> Optional[SlotSynthesisDraft]:
        del day_key, slot_key, persona_name
        self.seen_events.append([ev.summary for ev in events])
        background = " ".join([s.content for s in existing_stances] + [f"{a.title}{a.summary}" for a in existing_arcs])
        self.seen_background.append(background)
        if self.fail_on_call == len(self.seen_events):
            return None
        text = " ".join([*(ev.summary for ev in events), background]).strip()
        # 出处故意全部写成第一条事件，模拟模型把私聊内容挂到别的事件名下
        first_id = events[0].id
        return SlotSynthesisDraft(
            body=text,
            public_body=text,
            group_body=text,
            mood_tag=text[-24:],
            unfinished_thread=text[-100:],
            anchors=[AnchorCandidate(anchor_type="stance", content=f"喜欢{text}", source_event_id=first_id)],
            topics=[TopicCandidate(title=text, summary=text, reaction=text, source_event_id=first_id)],
            arcs=[ArcCandidate(title=text, summary=text, public_summary=text)],
        )


@dataclass
class DigestEnv:
    """一套接了假整理器的整理环境。"""

    db: MaiGODatabase
    llm: EchoEverywhereLLM
    synthesizer: ChronicleSynthesizer
    projector: ViewProjector

    async def ingest(self, *visibilities: str) -> None:
        """按给定可见范围依次入库本人发言，每条带对应的标记文字。"""
        texts = {"public": _PUBLIC_TEXT, "group": _GROUP_TEXT, "private": _PRIVATE_TEXT}
        repo = ExperienceEventRepo(clock_ms=lambda: _NOW_MS)
        events = [
            NewExperienceEvent(
                idempotency_key=f"vis-{idx}-{vis}",
                branch_id="maibot",
                occurred_at_ms=_NOW_MS + idx,
                kind="speech",
                actor_role="self",
                visibility=vis,
                summary=texts[vis],
                verbatim=texts[vis],
            )
            for idx, vis in enumerate(visibilities)
        ]
        await self.db.run(lambda c: repo.ingest_batch(c, events))

    async def morning_slot(self) -> DailyChronicleRow:
        """读取测试当天上午的纪要。"""
        repo = DailyChronicleRepo(clock_ms=lambda: _NOW_MS)
        row = await self.db.run(lambda c: repo.get_slot(c, day_key=_DAY_KEY, slot_key="morning"))
        assert row is not None
        return row

    async def brief(self, visibility: str) -> str:
        """取某个可见范围下的稳定背景与实时动态全文。"""
        view = await self.projector.build_context(branch_id="amaidesu", target_visibility=visibility)
        return f"{view.stable_brief}\n{view.live_context}"


@pytest.fixture
async def env(tmp_path: Path) -> DigestEnv:
    """搭建临时库与假整理器。"""
    db = MaiGODatabase(tmp_path / "vis.sqlite3", clock_ms=lambda: _NOW_MS)
    await db.initialize()
    identity = IdentityService(db, identity_salt="test-salt", clock_ms=lambda: _NOW_MS)
    llm = EchoEverywhereLLM()
    synthesizer = ChronicleSynthesizer(
        db,
        identity=identity,
        config=SynthesizerConfig(auto_background=False),
        clock_ms=lambda: _NOW_MS,
        llm_client=llm,
    )
    retrieval = HybridRecallService(db, identity=identity, clock_ms=lambda: _NOW_MS)
    projector = ViewProjector(db, identity=identity, retrieval=retrieval, clock_ms=lambda: _NOW_MS)
    return DigestEnv(db=db, llm=llm, synthesizer=synthesizer, projector=projector)


def test_fixture_time_falls_in_morning() -> None:
    """先确认固定时刻确实落在预期时段，避免其余断言查错行。"""
    assert compute_day_and_slot(_NOW_MS) == (_DAY_KEY, "morning")


async def test_private_events_never_reach_public_or_group_view(env: DigestEnv) -> None:
    """同一时段混有三种可见范围时，公开与群聊视图拿不到私聊内容，私聊视图照常完整。"""
    # 私聊排在最前：假整理器会把所有内容挂到这一条名下
    await env.ingest("private", "public", "group")
    await env.synthesizer.synthesize_pending(force_seal=True)

    for visibility in ("public", "group"):
        text = await env.brief(visibility)
        assert _PRIVATE_TEXT not in text
        assert _PUBLIC_TEXT in text
        assert _GROUP_TEXT in text
    assert _PRIVATE_TEXT in await env.brief("private")

    # 三种视图共用的字段在库里就不能带私聊内容（检索与导出也直接读它们）
    slot = await env.morning_slot()
    for shared in (slot.public_body, slot.group_body, slot.mood_tag, slot.unfinished_thread):
        assert shared
        assert _PRIVATE_TEXT not in shared
    assert _PRIVATE_TEXT in slot.body


async def test_misattributed_private_content_is_not_stored_as_shareable(env: DigestEnv) -> None:
    """模型把私聊内容挂到群聊事件名下时，也不能存成群聊可见的观点、话题或主线。"""
    await env.ingest("group", "private")
    await env.synthesizer.synthesize_pending(force_seal=True)

    anchors = await env.db.run(lambda c: PersonaAnchorRepo().list_anchors(c, visibilities=["public", "group"]))
    topics = await env.db.run(lambda c: TopicSeedRepo().list_all(c))
    arcs = await env.db.run(lambda c: LifeArcRepo().list_arcs(c))
    assert anchors and arcs
    assert all(_PRIVATE_TEXT not in a.content for a in anchors)
    assert all(_PRIVATE_TEXT not in f"{t.title}{t.summary}{t.reaction}" for t in topics)
    assert all(_PRIVATE_TEXT not in f"{a.title}{a.summary}{a.public_summary}" for a in arcs)


async def test_slot_without_private_events_uses_single_request(env: DigestEnv) -> None:
    """没有私聊事件的时段只请求一次模型。"""
    await env.ingest("public", "group")
    await env.synthesizer.synthesize_pending(force_seal=True)

    assert env.llm.seen_events == [[_PUBLIC_TEXT, _GROUP_TEXT]]
    slot = await env.morning_slot()
    assert slot.body and slot.body == slot.public_body == slot.group_body


async def test_private_only_slot_leaves_shared_fields_empty(env: DigestEnv) -> None:
    """只有私聊的时段请求一次，公开版、群聊版和共用字段留空，私聊来源的观点仍以私聊范围入账。"""
    await env.ingest("private")
    await env.synthesizer.synthesize_pending(force_seal=True)

    assert env.llm.seen_events == [[_PRIVATE_TEXT]]
    slot = await env.morning_slot()
    assert _PRIVATE_TEXT in slot.body
    assert (slot.public_body, slot.group_body, slot.mood_tag, slot.unfinished_thread) == ("", "", "", "")
    anchors = await env.db.run(lambda c: PersonaAnchorRepo().list_anchors(c))
    assert [a.visibility for a in anchors] == ["private"]
    assert await env.db.run(lambda c: LifeArcRepo().list_arcs(c)) == []


async def test_private_stance_is_not_background_for_shareable_request(env: DigestEnv) -> None:
    """已入账的私聊观点不作为去重对照发给公开与群聊版的整理请求。"""
    await env.ingest("private")
    await env.synthesizer.synthesize_pending(force_seal=True)
    # 换一批事件键再入库一条群聊发言，触发同一时段的第二轮整理
    repo = ExperienceEventRepo(clock_ms=lambda: _NOW_MS)
    follow_up = NewExperienceEvent(
        idempotency_key="vis-follow-up",
        branch_id="maibot",
        occurred_at_ms=_NOW_MS + 100,
        kind="speech",
        actor_role="self",
        visibility="group",
        summary=_GROUP_TEXT,
        verbatim=_GROUP_TEXT,
    )
    await env.db.run(lambda c: repo.ingest_batch(c, [follow_up]))
    env.llm.seen_events.clear()
    env.llm.seen_background.clear()
    await env.synthesizer.synthesize_pending(force_seal=True)

    assert env.llm.seen_events == [[_GROUP_TEXT], [_PRIVATE_TEXT, _GROUP_TEXT]]
    assert _PRIVATE_TEXT not in env.llm.seen_background[0]
    assert _PRIVATE_TEXT in env.llm.seen_background[1]
    assert _PRIVATE_TEXT not in await env.brief("public")
    assert _PRIVATE_TEXT not in await env.brief("group")


@pytest.mark.parametrize("fail_on_call", [1, 2])
async def test_failed_request_falls_back_to_rule_draft(env: DigestEnv, fail_on_call: int) -> None:
    """两次请求任一失败都整段回落规则整理，留给空闲补写，且不漏私聊。"""
    env.llm.fail_on_call = fail_on_call
    await env.ingest("group", "private")
    await env.synthesizer.synthesize_pending(force_seal=True)

    # 第一次就失败时不再发第二次请求
    assert len(env.llm.seen_events) == fail_on_call
    slot = await env.morning_slot()
    assert slot.draft_source == "rule"
    assert _PRIVATE_TEXT in slot.body
    assert _PRIVATE_TEXT not in f"{slot.public_body}{slot.group_body}{slot.mood_tag}{slot.unfinished_thread}"


@pytest.mark.parametrize("shared", ["public", "group"])
@pytest.mark.parametrize("separate", [False, True])
@pytest.mark.parametrize("same", [False, True])
async def test_rule_stance_repeated_across_scopes(shared: str, separate: bool, same: bool) -> None:
    """同一时段内先私聊后公开，原话相同才接替；相近但能并存的偏好各自保留。"""
    def clock() -> int:
        return _NOW_MS

    db = MaiGODatabase(":memory:", clock_ms=clock)
    repo = ExperienceEventRepo(clock_ms=clock)
    anchors = PersonaAnchorRepo(clock_ms=clock)
    synth = ChronicleSynthesizer(
        db, identity=IdentityService(db, clock_ms=clock), config=SynthesizerConfig(auto_background=False), clock_ms=clock
    )
    first = "我喜欢喝冰拿铁"
    second = first if same else "我喜欢喝热拿铁"
    try:
        for i, (scope, text) in enumerate([("private", first), (shared, second)]):
            event = NewExperienceEvent(
                idempotency_key=f"stance-{i}", branch_id="maibot", occurred_at_ms=clock() - 2 + i,
                kind="speech", actor_role="self", visibility=scope, summary=text, verbatim=text,
            )
            result = await db.run(lambda c, ev=event: repo.ingest_batch(c, [ev]))
            if separate or i == 1:
                await synth.synthesize_pending(force_seal=True)

        rows = await db.run(lambda c: anchors.list_anchors(c, anchor_type="stance"))
        assert len(rows) == 2
        visible, private = rows
        assert (visible.visibility, visible.content, visible.status) == (shared, second, "active")
        assert visible.source_event_id == result.inserted_ids[0]
        assert (private.visibility, private.content) == ("private", first)
        assert private.status == ("superseded" if same else "active")
        assert private.superseded_by_id == (visible.id if same else None)
    finally:
        await db.close()
