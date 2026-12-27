# maigo-client

MaiGO 接入端共用的异步 Python 客户端。它负责发请求、归类失败、订阅实时通知，以及断线后补发。上报什么、背景怎么放进提示词，由各接入端自己决定。

需要 Python 3.12 以上，唯一的直接依赖是 `httpx`。许可证与 MaiGO 相同（MIT）。

## 安装

这个包还没有发布到 PyPI，用 uv 从 Git 安装，并固定到一个提交：

```toml
[project]
dependencies = ["maigo-client"]

[tool.uv.sources]
maigo-client = { git = "https://github.com/Mai-with-u/MaiGO", subdirectory = "packages/maigo-client", rev = "<提交号>" }
```

## 调用接口

```python
from maigo_client import HttpMaiGOClient, MaiGORejected, MaiGOUnavailable

client = HttpMaiGOClient("http://127.0.0.1:8768", token="访问令牌")
try:
    context = await client.get_context(branch_id="demo", target_visibility="group")
except MaiGOUnavailable:
    context = {}  # 没有共享记忆时照常运行
finally:
    await client.close()
```

成功时返回响应的 JSON 对象，请求体按[协议](../../docs/architecture/protocol.md)原样传入。失败时抛下面几种异常，`status` 是 HTTP 状态码：

| 异常 | 什么时候抛 | 怎么处理 |
| --- | --- | --- |
| `MaiGOUnavailable` | 连不上、超时、3xx、5xx，或响应不是 JSON 对象 | 稍后重试 |
| `MaiGORejected` | 4xx | 重试没有用，丢弃并记日志 |
| `MaiGOAuthError` | 401、403，是 `MaiGORejected` 的子类 | 停下，等人修正令牌 |

实时接口默认 5 秒超时，签入与批量写入默认 30 秒，都可以在构造时或单次调用时改。默认不读取系统代理变量；要经代理访问时传 `trust_env=True`。

`stream_notifications()` 逐条产出 `(事件名, 数据)`。它不会自动重连，断线后由接入端决定等多久再连。

## 断线补发

```python
from pathlib import Path

from maigo_client import MaiGOAuthError, PendingItem, PendingKind, PendingQueue

queue = PendingQueue(Path("data/maigo_pending.jsonl"))
queue.append(PendingItem(PendingKind.EVENT, event["idempotency_key"], event))

result = await queue.replay(client)
if isinstance(result.error, MaiGOAuthError):
    ...  # 停止补发，提示检查令牌
```

内容先写进文件，再按次序发送。被拒收的条目会去掉并放进 `result.rejected`；令牌有问题或服务不可用时停下，剩下的留到下一轮。一个文件只能由一个进程使用。
