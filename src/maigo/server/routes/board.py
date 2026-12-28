"""留言板 HTTP 路由（``/api/v1/board``）：贴留言与取留言附图。"""

from __future__ import annotations

from sqlite3 import Connection

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field

from maigo.core.board import BoardPostRejected, to_projection
from maigo.core.interactions import KIND_BOARD, KIND_MEDIA, note_interaction
from maigo.core.models import BoardMaterialDraft
from maigo.core.privacy import branch_label
from maigo.server.auth import CtxDep, require_auth
from maigo.server.schemas import BoardMessageIn, BoardMessageOut, BoardPostOut, to_board_message_out, to_new_event

router = APIRouter(dependencies=[Depends(require_auth)])


@router.post("/api/v1/board/messages", response_model=BoardPostOut)
async def post_board_message(payload: BoardMessageIn, ctx: CtxDep) -> BoardPostOut:
    """贴一条留言：写成一条原始事件并常驻留言板，提及别的端。"""
    # 往来先补种类和贴留言的端；被拒时原因由异常处理器按抛出的说明记录，留言正文不入往来记录
    note_interaction(kind=KIND_BOARD, branch_id=payload.branch_id.strip())
    try:
        # 到这一步只剩请求模型；转成核心层的事件与材料再交给用例，核心层不认识接口层的类型
        result = await ctx.board.post_message(
            to_new_event(payload),
            targets=payload.to,
            materials=[
                BoardMaterialDraft(kind=item.kind, media_id=item.media_id, url=item.url, title=item.title)
                for item in payload.materials
            ],
        )
    except BoardPostRejected as exc:
        # 业务规则拒绝回 400：原因带上字段位置与一句话说明，往来记录同享这段文字
        raise HTTPException(status_code=400, detail=f"{exc.field}：{exc.reason}") from exc
    # 往来要点只记编号与提及了哪些端，绝不出现留言正文、链接地址与图片内容。
    # 重复提交时在末尾写明返回的是已有的那条，排障时才分得清是重试还是又贴了一条
    targets = "、".join(branch_label(target) for target in payload.to)
    summary = f"贴留言 #{result.message.id} · 提及 {targets}"
    if result.deduplicated:
        summary += " · 重复提交"
    note_interaction(kind=KIND_BOARD, summary=summary)
    return BoardPostOut(
        ok=True,
        message_id=result.message.id,
        event_id=result.message.source_event_id,
        deduplicated=result.deduplicated,
    )


@router.get("/api/v1/board/materials/{material_id}")
async def read_board_material(material_id: int, ctx: CtxDep) -> Response:
    """取一条留言附图的图片字节；不是图片或文件已经不在了回 404。"""
    # 往来先补种类；材料编号不存在被拒时原因由异常处理器记录
    note_interaction(kind=KIND_MEDIA)
    found = await ctx.board.read_material(material_id)
    if found is None:
        raise HTTPException(status_code=404, detail="留言附图不存在或已不是图片")
    row, data = found
    note_interaction(kind=KIND_MEDIA, summary="取留言附图")
    return Response(content=data, media_type=row.mime_type or "application/octet-stream")


class Receipt(BaseModel):
    branch_id: str = Field(min_length=1, max_length=64)
    message_ids: list[int] = Field(min_length=1, max_length=32)


class EventKeys(BaseModel):
    branch_id: str = Field(min_length=1, max_length=64)
    keys: list[str] = Field(min_length=1, max_length=32)


@router.get("/api/v1/board/inbox")
async def pending_messages(ctx: CtxDep, branch_id: str = Query(min_length=1, max_length=64)) -> list[BoardMessageOut]:
    """只读领取明确要求回执的非私聊留言，客户端持久化后再确认。"""
    def load(conn: Connection) -> list[BoardMessageOut]:
        # 背景查询和签出永远不消费这类留言，投影仍要去除原始账号。
        rows = ctx.board_repo.list_unread_for_branch(
            conn, target_branch=branch_id.strip().lower(), visibilities=("public", "group"), limit=32, manual=True
        )
        known = [item.external_id for item in ctx.persons_repo.list_all_identities(conn)] if rows else []
        return [to_board_message_out(to_projection(row, known)) for row in rows]

    return await ctx.db.run(load)


@router.post("/api/v1/board/received")
async def acknowledge(payload: Receipt, ctx: CtxDep) -> dict[str, int]:
    # 仅确认本分支当前可取的留言，避免误改普通通知或私聊的阅读状态。
    rows = await pending_messages(ctx, payload.branch_id)
    ids = [row.id for row in rows if row.id in payload.message_ids]
    return {"count": await ctx.board.mark_read(message_ids=ids, target_branch=payload.branch_id)}


@router.post("/api/v1/events/received")
async def received_events(payload: EventKeys, ctx: CtxDep) -> list[str]:
    # 上报方只按本分支的幂等键确认持久化结果，不返回原文或账号。
    def lookup(conn: Connection) -> list[str]:
        marks = ",".join("?" for _ in payload.keys)
        rows = conn.execute(
            f"SELECT idempotency_key FROM experience_events WHERE branch_id=? AND idempotency_key IN ({marks})",
            (payload.branch_id.strip(), *payload.keys),
        )
        return [row[0] for row in rows]

    return await ctx.db.run(lookup)
