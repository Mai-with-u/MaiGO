"""MaiGO 客户端异常：按“重试有没有用”分类，接入端据此决定保留、丢弃还是停下。"""

from __future__ import annotations

from typing import Optional


class MaiGOError(RuntimeError):
    """所有 MaiGO 客户端异常的基类；``status`` 是 HTTP 状态码，没收到响应时为 None。"""

    def __init__(self, message: str, *, status: Optional[int] = None) -> None:
        super().__init__(message)
        self.status = status


class MaiGOUnavailable(MaiGOError):
    """暂时用不了：连不上、超时、服务端出错或响应不是约定的 JSON，稍后重试可能成功。"""


class MaiGORejected(MaiGOError):
    """服务端明确拒收（HTTP 4xx），原样重试不会成功。"""


class MaiGOAuthError(MaiGORejected):
    """令牌无效或没有权限（HTTP 401/403）：要等人修正配置，待补发的内容不能丢。"""


def error_for_status(status: int, detail: str) -> MaiGOError:
    """把非 2xx 状态码归到对应的异常；3xx 按暂时不可用处理，不跟随重定向。"""
    message = f"HTTP {status}: {detail}"
    if status in (401, 403):
        return MaiGOAuthError(message, status=status)
    if 400 <= status < 500:
        return MaiGORejected(message, status=status)
    return MaiGOUnavailable(message, status=status)
