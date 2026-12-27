"""MaiGO 接入端共用的异步客户端：HTTP 接口、错误分类、通知流与断线补发队列。"""

from maigo_client.client import HttpMaiGOClient
from maigo_client.errors import MaiGOAuthError, MaiGOError, MaiGORejected, MaiGOUnavailable
from maigo_client.pending import PendingItem, PendingKind, PendingQueue, ReplayResult

__all__ = [
    "HttpMaiGOClient",
    "MaiGOAuthError",
    "MaiGOError",
    "MaiGORejected",
    "MaiGOUnavailable",
    "PendingItem",
    "PendingKind",
    "PendingQueue",
    "ReplayResult",
]
